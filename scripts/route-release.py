#!/usr/bin/env python3
"""Select one release build and import only that attempt's verified artifacts."""

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import zipfile


class Unavailable(Exception):
    """The service cannot start or observe the build."""


class IntegrityError(Exception):
    """Build or artifact verification failed."""


class Indeterminate(IntegrityError):
    """Observation is untrustworthy; do not cancel or start another build."""


def build_job(snapshot):
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get('jobs'), list):
        raise Indeterminate('Invalid build job snapshot.')
    jobs = snapshot['jobs']
    if 'total_count' in snapshot and (type(snapshot['total_count']) is not int
                                     or snapshot['total_count'] != len(jobs)):
        raise Indeterminate('Incomplete build job snapshot.')
    if any(not isinstance(item, dict) or not isinstance(item.get('name'), str)
           or item.get('status') not in ('queued', 'in_progress', 'completed') for item in jobs):
        raise Indeterminate('Invalid build job entry.')
    matches = [item for item in jobs if item['name'] == 'build']
    if len(matches) > 1:
        raise IntegrityError('Ambiguous build job identity.')
    if not matches:
        return None
    job = matches[0]
    if ('runner_id' not in job or job.get('status') not in ('queued', 'in_progress', 'completed')
            or (job.get('runner_id') is not None and
                (type(job['runner_id']) is not int or job['runner_id'] < 0))
            or not isinstance(job.get('steps'), list)
            or any(not isinstance(step, dict) or not isinstance(step.get('name'), str)
                   or step.get('conclusion') not in (None, 'success', 'failure', 'cancelled',
                                                    'skipped', 'neutral', 'timed_out', 'action_required')
                   for step in job['steps'])
            or (job['status'] == 'completed' and job.get('conclusion') not in
                ('success', 'failure', 'cancelled', 'skipped', 'neutral', 'timed_out',
                 'action_required', 'startup_failure', 'stale'))):
        raise Indeterminate('Incomplete build job details.')
    return job


class Actions:
    def __init__(self, repository, token):
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository):
            raise Unavailable()
        self.root = f'https://api.github.com/repos/{repository}'
        self.headers = {'Authorization': f'Bearer {token}',
                        'Accept': 'application/vnd.github+json',
                        'X-GitHub-Api-Version': '2022-11-28'}

    def request(self, path, body=None, *, attempts=4, timeout=20):
        data = json.dumps(body).encode() if body is not None else None
        req = Request(self.root + path, data=data, headers=self.headers)
        for attempt in range(attempts):
            try:
                with urlopen(req, timeout=timeout) as response:
                    payload = response.read()
                    return json.loads(payload) if payload.strip() else {}
            except HTTPError as error:
                if data is not None or error.code not in (404, 429, 500, 502, 503, 504):
                    raise Unavailable() from None
            except (URLError, OSError, ValueError):
                if data is not None:
                    raise Unavailable() from None
            if attempt + 1 < attempts:
                time.sleep(2 ** attempt)
        raise Unavailable()

    def runners(self):
        return self.request('/actions/runners?per_page=100')['runners']

    def cancel(self, run_id):
        try:
            self.request(f'/actions/runs/{run_id}/cancel', {})
        except Unavailable:
            print('::warning::Could not confirm build cancellation. Its outputs are excluded.')

    def validation_interrupted(self, job_id):
        # GitHub folds composite steps into a single job step. Never print
        # private log data or forward authorization to the signed log host.
        result = subprocess.run([
            'curl', '--disable', '--silent', '--fail', '--location', '--proto', '=https',
            '--max-time', '20', '--max-filesize', '4194304', '--header', '@-',
            f'{self.root}/actions/jobs/{job_id}/logs'],
            input=('Authorization: ' + self.headers['Authorization'] + '\n').encode(),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if result.returncode:
            return False
        markers = (
            b'##[start-action display=Run validation suites;id=__self.__run]',
            b'##[error]The runner has received a shutdown signal.',
            b'##[end-action id=__self.__run;outcome=cancelled;conclusion=cancelled;',
            b'##[start-action display=Build, test, and prepare both release formats;id=__self.__run_4]',
            b'##[end-action id=__self.__run_4;outcome=skipped;conclusion=skipped;',
        )
        log = result.stdout
        return (all(log.count(marker) == 1 for marker in markers)
                and all(re.search(rb'(?m)^\d{4}-[0-9T:.Z-]+ ' + re.escape(marker), log)
                        for marker in markers)
                and sorted(markers, key=log.index) == list(markers)
                and log.count(b'##[end-action id=__self.__run_4;') == 1)

    def download(self, artifact_id, destination):
        # curl drops authorization when redirected to GitHub's signed storage URL.
        result = subprocess.run([
            'curl', '--silent', '--fail', '--location', '--proto', '=https',
            '--retry', '2', '--max-time', '600',
            '-H', 'Authorization: ' + self.headers['Authorization'],
            '-o', str(destination), f'{self.root}/actions/artifacts/{artifact_id}/zip'],
            stderr=subprocess.DEVNULL)
        if result.returncode:
            raise Unavailable()


def available(runner):
    labels = {label['name'].lower() for label in runner['labels']}
    return (runner['status'] == 'online' and not runner['busy']
            and 'release-build' in labels)


def recoverable_failure(job):
    """Accept only a positively identified failure before any candidate build."""
    steps = job['steps']
    if any(step.get('status') != 'completed' or step['conclusion'] not in ('success', 'skipped', 'failure')
           for step in steps):
        return False
    failures = [step['name'] for step in steps if step['conclusion'] == 'failure']
    if failures == ['Download candidate']:
        expected = {'Download candidate': 'failure', 'Verify trusted base': 'success'}
    elif failures == ['Checkout candidate source']:
        expected = {'Checkout candidate source': 'failure', 'Verify trusted base': 'skipped',
                    'Allow hosted recovery': 'success'}
    else:
        return False
    expected.update({'Restore candidate': 'skipped', 'Build candidate': 'skipped'})
    return all([step['conclusion'] for step in steps if step['name'] == name] == [conclusion]
               for name, conclusion in expected.items())


def failure_receipt(api, run, job):
    """Diagnostic only. A retry requires a fresh check of public run activity."""
    failed = [step['name'] for step in job['steps']
              if step.get('conclusion') not in ('success', 'skipped')]
    phases = {'Checkout candidate source': 'checkout', 'Verify trusted base': 'verify-base',
              'Download candidate': 'download', 'Restore candidate': 'restore',
              'Build candidate': 'build'}
    phase = phases.get(failed[0], 'unknown') if failed else 'unknown'
    evidence = f"terminal={job['conclusion']} first_step={phase} hosted_recovery=no"
    if (job['conclusion'] != 'cancelled' or failed != ['Build candidate']
            or any(step.get('status') != 'completed' for step in job['steps'])
            or any([step.get('conclusion') for step in job['steps'] if step['name'] == name] != [status]
                   for name, status in [('Verify trusted base', 'success'), ('Restore candidate', 'success'),
                                        ('Build candidate', 'cancelled')])
            or type(job.get('id')) is not int or job['id'] <= 0):
        return evidence + ' retry=review'
    try:
        if api.validation_interrupted(job['id']) is not True:
            return evidence + ' compilation=unknown retry=review'
        evidence += ' cause=runner-shutdown phase=validation compilation=skipped'
        # A second dispatch is a distinct run. Require a complete snapshot
        # since this dispatch and reject even a completed successor.
        created = run.get('created_at')
        if not isinstance(created, str) or not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ', created):
            return evidence + ' successor=unknown retry=review'
        listing = api.request('/actions/workflows/release-build.yml/runs?created=%3E%3D' + created)
        entries = listing.get('workflow_runs') if isinstance(listing, dict) else None
        if (isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], dict)
                and type(listing.get('total_count')) is int and listing['total_count'] == 1
                and all(type(entries[0].get(key)) is type(run[key]) and entries[0][key] == run[key]
                        for key in ('id', 'run_attempt', 'status', 'conclusion', 'display_title', 'created_at'))):
            return evidence + ' successor=none retry=failed-jobs-after-public-idle-check'
    except (Unavailable, OSError):
        pass
    return evidence + ' successor=unverified retry=review'


def completed_result(api, run_id, title, job):
    # The job endpoint is pinned to attempt 1. Also check the current run: an
    # operator may have already started another attempt of that same run.
    run = api.request(f'/actions/runs/{run_id}')
    if not isinstance(run, dict):
        raise Indeterminate('Invalid build run snapshot.')
    identities = ((run.get('id'), run_id), (run.get('run_attempt'), 1),
                  (job.get('run_id'), run_id), (job.get('run_attempt'), 1))
    if run.get('display_title') != title or any(type(value) is not int or value != expected
                                                for value, expected in identities):
        raise Indeterminate('Build identity could not be verified.')
    if run.get('status') != 'completed' or run.get('conclusion') != job['conclusion']:
        raise Indeterminate('Build completion could not be verified.')
    if job['conclusion'] == 'success':
        return run_id, 'Selected build completed. Artifact verification follows.'
    if job['conclusion'] != 'failure' or not recoverable_failure(job):
        raise IntegrityError('Build ended without a recoverable result. ' + failure_receipt(api, run, job))
    if any(step['name'] == 'Checkout candidate source' and step['conclusion'] == 'failure'
           for step in job['steps']):
        return 0, 'Candidate checkout failed before compilation.'
    return 0, 'Candidate download failed before compilation.'


def monitor(api, run_id, title, clock=time.monotonic, sleep=time.sleep):
    start = clock()
    offline_since = None
    uncertain_since = None
    while True:
        try:
            job = build_job(api.request(f'/actions/runs/{run_id}/attempts/1/jobs'))
            if job is None:
                run = api.request(f'/actions/runs/{run_id}')
                if isinstance(run, dict) and run.get('status') == 'completed':
                    raise IntegrityError('Build workflow completed without its expected job.')
                raise Indeterminate('Build job not yet observable.')
            if job['status'] == 'completed':
                if not job['runner_id']:
                    raise IntegrityError('Build ended before assignment.')
                return completed_result(api, run_id, title, job)
            if job['status'] == 'in_progress' and job['runner_id']:
                runner = next((r for r in api.runners() if r['id'] == job['runner_id']), None)
                offline = runner is None or runner['status'] == 'offline'
            else:
                offline = False
        except (Indeterminate, Unavailable):
            if uncertain_since is None:
                uncertain_since = clock()
            if clock() - uncertain_since >= 120:
                raise Indeterminate('Build observation remained incomplete; reconcile the selected run.') from None
            offline_since = None
            sleep(10)
            continue
        uncertain_since = None
        if (job['status'] == 'queued' or not job['runner_id']) and clock() - start >= 120:
            raise Indeterminate('Build assignment is unresolved.')
        if offline:
            if offline_since is None:
                offline_since = clock()
            if clock() - offline_since >= 90:
                raise Indeterminate('Build completion is unresolved.')
        else:
            offline_since = None
        sleep(10)


def select(api, inputs):
    if not any(available(runner) for runner in api.runners()):
        return 0, 'No eligible runner was idle.'
    title = f"Source {inputs['source_run_id']} attempt {inputs['source_attempt']}"
    try:
        reply = api.request('/actions/workflows/release-build.yml/dispatches',
                            {'ref': 'main', 'return_run_details': True, 'inputs': inputs})
    except Unavailable:
        raise Indeterminate('Dispatch acknowledgment is unresolved.') from None
    run_id = reply.get('workflow_run_id') if isinstance(reply, dict) else None
    if type(run_id) is not int or run_id < 1:
        raise Indeterminate('Dispatch acknowledgment is unresolved.')
    try:
        return monitor(api, run_id, title)
    except (KeyboardInterrupt, SystemExit):
        api.cancel(run_id)
        raise


def unpack(path, kind, directory, version):
    tag = rf'codex-codex-v{re.escape(version)}-[a-f0-9]{{16}}-[a-z0-9]{{16}}'
    patterns = ([tag + suffix for suffix in ('-x86_64-linux\\.nar\\.zst', '-manifest\\.json', '-SHA256SUMS')]
                if kind == 'nix' else [rf'codex-native-{re.escape(version)}-[a-f0-9]{{64}}-linux-x86_64\.tar\.gz'])
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        names = [entry.filename for entry in entries]
        if (len(names) != len(patterns)
                or any(sum(bool(re.fullmatch(p, name)) for name in names) != 1 for p in patterns)):
            raise IntegrityError('Unexpected release file inventory.')
        directory.mkdir()
        for entry in entries:
            if stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG):
                raise IntegrityError('Release artifact contains a special file.')
            with archive.open(entry) as source, (directory / entry.filename).open('xb') as dest:
                shutil.copyfileobj(source, dest)


def import_assets(api, run_id, sha, version, root):
    items = api.request(f'/actions/runs/{run_id}/artifacts')['artifacts']
    expected = {f'{kind}-{sha}': kind for kind in ('nix', 'native')}
    if len(items) != 2 or {a['name'] for a in items} != expected.keys():
        raise IntegrityError('Candidate artifact set is incomplete.')
    with tempfile.TemporaryDirectory(dir=root) as scratch:
        staging = Path(scratch)
        for item in items:
            if (item['expired'] or item['workflow_run']['id'] != run_id
                    or type(item['id']) is not int or item['id'] < 1):
                raise IntegrityError('Invalid candidate artifact provenance.')
            archive = staging / 'artifact.zip'
            api.download(item['id'], archive)
            with archive.open('rb') as data:
                digest = hashlib.file_digest(data, 'sha256').hexdigest()
            if item['digest'] != f'sha256:{digest}':
                raise IntegrityError('Candidate artifact digest mismatch.')
            kind = expected[item['name']]
            unpack(archive, kind, staging / kind, version)
            archive.unlink()
        for kind in ('nix', 'native'):
            (staging / kind).rename(root / f'{kind}-assets')


def previous_public_route(api, current):
    """Sample recent successful public builds. Never use history to select a runner."""
    def read(path):
        return api.request('/actions/' + path, attempts=1, timeout=3)

    runs = read('workflows/update.yml/runs?branch=main&status=success&per_page=100')
    # Most successful scheduled runs are short no-op probes. Limit job reads even
    # when queued probes appear long-running or older workflow names differ.
    inspected = 0
    for run in runs['workflow_runs']:
        run_id = run['id']
        if type(run_id) is not int or run_id == current:
            continue
        elapsed = datetime.fromisoformat(run['updated_at']) - datetime.fromisoformat(run['run_started_at'])
        if elapsed.total_seconds() < 60:
            continue
        jobs = read(f'runs/{run_id}/jobs')['jobs']
        for job in jobs:
            if job['name'] != 'Build once and prepare both release formats' or job['conclusion'] != 'success':
                continue
            steps = {step['name']: step['conclusion'] for step in job['steps']}
            selection = steps.get('Import verified build artifacts'), steps.get('Install Nix')
            if selection == ('skipped', 'success'):
                return 'hosted', run_id
            if selection == ('success', 'skipped'):
                return 'import', run_id
        inspected += 1
        if inspected >= 4:
            break
    return None


def report_route(env, run_id, reason):
    """Emit only fixed labels and a public run number, never service identifiers."""
    level = 'notice'
    message = f"x86_64 build: {'artifact import' if run_id else 'GitHub-hosted'}. {reason}"
    if not run_id and env.get('BUILD_REPOSITORY') and env.get('BUILD_DISPATCH_TOKEN'):
        message += ' Using hosted fallback.'
        try:
            api = Actions('xunzhou/codex-nix', env['ROUTE_HISTORY_TOKEN'])
            previous = previous_public_route(api, int(env['SOURCE_RUN_ID']))
        except Exception:
            # Even an unexpected API shape must not affect the release.
            message += ' Public routing history unavailable.'
        else:
            if previous and previous[0] == 'hosted':
                level = 'warning'
                message += (f' Repeated hosted routing (also public run {previous[1]}).'
                            ' Check runner availability and recent build failures.')
    print(f'::{level}::{message}')
    write_summary(env, message)


def write_summary(env, message):
    if env.get('GITHUB_STEP_SUMMARY'):
        try:
            with open(env['GITHUB_STEP_SUMMARY'], 'a') as summary:
                print(f'### Release routing\n\n{message}', file=summary)
        except OSError:
            print('::notice::Release routing summary unavailable.')


def main(mode):
    env = os.environ
    if mode == 'select':
        run_id, reason = 0, 'Using default build configuration.'
        if env.get('BUILD_REPOSITORY') and env.get('BUILD_DISPATCH_TOKEN'):
            try:
                api = Actions(env['BUILD_REPOSITORY'], env['BUILD_DISPATCH_TOKEN'])
                inputs = {key: env[key.upper()] for key in
                          ('source_run_id', 'source_base', 'source_sha', 'bundle_sha256', 'version')}
                inputs['source_attempt'] = env['GITHUB_RUN_ATTEMPT']
                run_id, reason = select(api, inputs)
            except Unavailable:
                reason = 'Build service unavailable before dispatch.'
            except IntegrityError as error:
                # Only fixed, sanitized diagnostics from the selector.
                message = str(error)
                if isinstance(error, Indeterminate):
                    message += ' state=unverified retry=review'
                print(f'::error::{message}')
                write_summary(env, message)
                raise
        with open(env['GITHUB_OUTPUT'], 'a') as output:
            print(f'run_id={run_id}', file=output)
        report_route(env, run_id, reason)
    elif mode == 'import':
        api = Actions(env['BUILD_REPOSITORY'], env['BUILD_DISPATCH_TOKEN'])
        import_assets(api, int(env['BUILD_RUN_ID']), env['SOURCE_SHA'], env['VERSION'],
                      Path(env['RUNNER_TEMP']))
    else:
        raise ValueError('Unknown operation.')


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        main(sys.argv[1])
    except (Unavailable, IntegrityError) as exc:
        sys.exit(str(exc) or 'Build service unavailable during artifact transfer.')
