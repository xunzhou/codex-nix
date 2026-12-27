#!/usr/bin/env python3
"""Decide whether to start the stable updater before installing build tools."""
import argparse
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import os
import json
from pathlib import Path
import re
import runpy
import subprocess
import sys
import time

REPOSITORY = 'xunzhou/codex-nix'
VERSION = r'(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)'
STABLE = re.compile('rust-v(' + VERSION + ')')
PUBLISHED = re.compile('bundle-codex-v(' + VERSION + r')-[a-f0-9]{16}-[0-9a-z]{16}')
NATIVE_ASSET = re.compile(r'codex-(?:native-' + VERSION + r'-[a-f0-9]{64}-linux-(?:x86_64|aarch64)'
                          r'|recipe-' + VERSION + r'-[a-f0-9]{64})\.tar\.gz')
ROOT = Path(__file__).resolve().parent.parent
# Documentation, independent CI checks and the route decision do not enter the
# published artifacts. Compare every other tracked path, including new files.
NON_PACKAGING_FILES = ('README.md', 'AGENTS.md', 'PATCHES.md', '.github/workflows/check.yml',
                       'scripts/probe-update.py', 'scripts/route-release.py',
                       'scripts/maintain.py', 'tests/maintain.py',
                       'scripts/dots.py', 'scripts/release_listing.py', 'tests/dots.py',
                       'scripts/alpha-check.py', 'tests/alpha-check.py', 'ALPHA.md',
                       'scripts/feature.py', 'tests/feature.py', 'FEATURES.md', 'justfile',
                       'scripts/pr-evidence.py', 'tests/pr-evidence.py', 'DOTS.md',
                       'tests/update-probe.py', 'tests/route-release.py')
# Rechecking a publication script on push can leave the existing Nix tag in
# place. Scheduled recovery compares only Nix inputs and the native recipe
# keys below, so CI-only changes do not keep triggering successful builds.
NIX_INPUTS = ('flake.nix', 'flake.lock', 'package.nix', 'build.json', 'patches',
              'scripts/cargo-dependency-seed.py', 'scripts/patch-coverage.py',
              'tests/patch-coverage.json')


class ProbeDiagnostic(ValueError):
    """Public message constructed only from fixed labels and validated status."""


@contextmanager
def phase(label):
    try:
        yield
    except ProbeDiagnostic:
        raise
    except subprocess.TimeoutExpired:
        raise ProbeDiagnostic(f'{label}: timeout') from None
    except OSError:
        raise ProbeDiagnostic(f'{label}: I/O failure') from None
    except (ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        raise ProbeDiagnostic(f'{label}: invalid data or operation failed') from None


def command(*args, label='Git'):
    with phase(label):
        result = subprocess.run(args, capture_output=True, text=True, timeout=120)
        if result.returncode:
            raise ProbeDiagnostic(f'{label}: command failed')
    return result.stdout


class TransientMetadataError(ProbeDiagnostic):
    pass


def api(path, label, attempts=3):
    for attempt in range(attempts):
        try:
            result = subprocess.run(['gh', 'api', '--method', 'GET', path],
                                    capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired as error:
            if attempt == attempts - 1:
                raise TransientMetadataError(f'{label}: timeout') from error
        except (OSError, UnicodeError):
            raise ProbeDiagnostic(f'{label}: invocation or decoding failed') from None
        else:
            if result.returncode == 0:
                try:
                    return json.loads(result.stdout)
                except ValueError:
                    raise ProbeDiagnostic(f'{label}: invalid JSON') from None
            status = re.search(r'\bHTTP ([1-5][0-9]{2})\b', result.stderr)
            detail = 'HTTP ' + status[1] if status else 'command failed'
            # Only known transient GET failures may retry or use smaller pages.
            cancelled = re.fullmatch(
                r'stream error: stream ID [0-9]+; CANCEL; received from peer',
                result.stderr.strip())
            if cancelled:
                detail = 'peer cancellation'
            if not cancelled and not re.search(r'HTTP (?:500|502|503|504)\b', result.stderr):
                raise ProbeDiagnostic(f'{label}: {detail}')
            if attempt == attempts - 1:
                raise TransientMetadataError(f'{label}: {detail}')
        time.sleep(attempt + 1)


def discover_releases():
    if os.environ.get('CODEX_COMPACT_RELEASES') == '1':
        with phase('upstream GraphQL release list'):
            from release_listing import Interrupted, listing
            try:
                return listing()
            except Interrupted:
                print('Compact listing interrupted, using REST', file=sys.stderr)
    return upstream_releases()


def upstream_releases():
    # Match update.sh: select only from the first 100 published-list entries.
    # Malformed metadata and denials must not trigger a pagination fallback.
    try:
        batch = api('repos/openai/codex/releases?per_page=100', 'upstream release list', attempts=1)
    except TransientMetadataError:
        result = []
        for page in range(1, 21):
            batch = api(f'repos/openai/codex/releases?per_page=5&page={page}', f'upstream fallback page {page}')
            if not isinstance(batch, list) or len(batch) > 5:
                raise ProbeDiagnostic(f'upstream fallback page {page}: invalid shape')
            result.extend(batch)
            if len(batch) < 5:
                break
        return result
    if not isinstance(batch, list) or len(batch) > 100:
        raise ProbeDiagnostic('invalid upstream release listing')
    return batch


def releases(repository):
    # Traverse complete pages; never decide from a failed or truncated listing.
    result = []
    for page in range(1, 101):
        batch = api(f'repos/{repository}/releases?per_page=100&page={page}', 'patched release list')
        if not isinstance(batch, list) or len(batch) > 100:
            raise ProbeDiagnostic('patched release list: invalid page')
        result.extend(batch)
        if len(batch) < 100:
            return result
    raise ProbeDiagnostic('release listing exceeds page limit')


def published(release):
    return (isinstance(release, dict) and release.get('draft') is False
            and release.get('prerelease') is False)


class PushMetadataError(ValueError):
    pass


def public_latest():
    # Pushes have no Actions credential. Ignore user curl configuration as well.
    url = f'https://api.github.com/repos/{REPOSITORY}/releases/latest'
    try:
        reply = subprocess.run(
            ['curl', '--disable', '--silent', '--show-error', '--proto', '=https',
             '--connect-timeout', '5', '--max-time', '20', '--write-out', '\n%{http_code}', url],
            capture_output=True, text=True, timeout=120)
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as error:
        raise PushMetadataError('curl invocation, decoding or timeout') from error
    if reply.returncode:
        raise PushMetadataError(f'curl exit {reply.returncode}')
    body, _, status = reply.stdout.rpartition('\n')
    if status == '404':
        return None
    if status != '200':
        code = status if re.fullmatch(r'[1-5][0-9]{2}', status) else 'unknown'
        raise PushMetadataError('HTTP ' + code)
    try:
        release = json.loads(body)
    except ValueError as error:
        raise PushMetadataError('invalid JSON') from error
    if not isinstance(release, dict) or not isinstance(release.get('tag_name'), str):
        raise PushMetadataError('invalid release fields')
    return release


@phase('Git comparison')
def same_release_inputs(tag, revision, base, *, push):
    if not isinstance(revision, str) or not re.fullmatch('[0-9a-f]{40}', revision):
        return False
    if subprocess.run(['git', 'cat-file', '-e', revision + '^{commit}'],
                      capture_output=True, timeout=10).returncode:
        return False
    paths = NIX_INPUTS
    if push:
        paths = ['.', *(':(top,exclude,literal)' + path for path in NON_PACKAGING_FILES)]
    if command('git', 'diff', '--no-ext-diff', '--no-renames', '--ignore-submodules=none',
               '--name-only', '-z', revision, base, '--', *paths):
        return False
    ref = 'refs/tags/' + tag
    # The probe checkout fetches main without tags. Resolve lightweight and
    # annotated tags against the origin, never a branch named by target_commitish.
    rows = command('git', 'ls-remote', 'origin', ref, ref + '^{}', label='Git release tag').splitlines()
    refs = {name: sha for sha, name in (line.split('\t') for line in rows)}
    return refs.get(ref + '^{}', refs.get(ref)) == revision


@phase('release fields or recipe')
def complete_release(release, version, base, *, push=False, checkout=ROOT):
    if not published(release):
        return False
    if not isinstance(release.get('published_at'), str):
        raise ValueError('missing public release timestamp')
    published_at = datetime.fromisoformat(release['published_at'].replace('Z', '+00:00'))
    if published_at.utcoffset() is None:
        raise ValueError('invalid public release timestamp')
    tag = release['tag_name']
    match = PUBLISHED.fullmatch(tag)
    if not match or match[1] != version or not same_release_inputs(
            tag, release.get('target_commitish'), base, push=push):
        return False
    # Use the publisher's native key algorithm, including patch bytes, on both
    # architectures. A same-version tarball from another recipe does not count.
    native = runpy.run_path(str(checkout / 'scripts/install-source-codex.py'))
    recipe = native['load_recipe'](checkout / 'build.json', version)
    patches = [checkout / 'patches' / name for name in recipe['patches']]
    nix = 'codex-' + tag.removeprefix('bundle-')
    names = {nix + suffix for suffix in ('-x86_64-linux.nar.zst', '-manifest.json', '-SHA256SUMS')}
    for machine in ('x86_64', 'aarch64'):
        key = native['recipe_key'](recipe, patches, version, machine=machine)
        names.update((f'codex-native-{key}-linux-{machine}.tar.gz', f'codex-recipe-{key}.tar.gz'))
    assets = release.get('assets')
    if not isinstance(assets, list):
        raise ValueError('invalid public asset metadata')
    seen = set()
    for asset in assets:
        if (not isinstance(asset, dict) or not isinstance(asset.get('name'), str)
                or asset['name'] in seen or asset.get('state') != 'uploaded'
                or type(asset.get('size')) is not int or asset['size'] <= 0
                or not isinstance(asset.get('digest'), str)
                or not re.fullmatch('sha256:[a-f0-9]{64}', asset['digest'])):
            return False
        seen.add(asset['name'])
    # Publication preserves earlier native recipes under the same Nix tag.
    return names <= seen and all(NATIVE_ASSET.fullmatch(name) for name in seen - names)


@phase('attempt refs')
def attempts(version, base):
    prefix = f'refs/tags/codex-update-v{version}-{base}-attempt-'
    refs = command('git', 'ls-remote', '--refs', 'origin', prefix + '*').splitlines()
    entries = []
    for line in refs:
        value, ref = line.split()
        suffix = ref.removeprefix(prefix)
        if not re.fullmatch(r'[1-9][0-9]*', suffix) or not re.fullmatch(r'[a-f0-9]{40}', value):
            raise ValueError('invalid attempt marker')
        entries.append((int(suffix), value, ref))
    entries.sort()
    if [n for n, _, _ in entries] != list(range(1, len(entries) + 1)):
        raise ValueError('noncontiguous attempt markers')
    return prefix, entries


@phase('attempt metadata')
def previous_run(entry, version, base):
    number, value, ref = entry
    command('git', 'fetch', '--no-tags', 'origin', ref)
    raw = command('git', 'cat-file', 'commit', value)
    headers, message = raw.split('\n\n', 1)
    metadata = json.loads(message)
    if (metadata.get('version') != version or metadata.get('base') != base
            or metadata.get('attempt') != number or type(metadata.get('run')) is not int
            or metadata['run'] <= 0 or f'parent {base}' not in headers.splitlines()
            or command('git', 'rev-parse', value + '^{tree}').strip()
                != command('git', 'rev-parse', base + '^{tree}').strip()):
        raise ValueError('invalid attempt binding')
    run = api(f'repos/{REPOSITORY}/actions/runs/{metadata["run"]}', 'attempt run metadata')
    if (run.get('id') != metadata['run'] or run.get('repository', {}).get('full_name') != REPOSITORY
            or run.get('path') != '.github/workflows/update.yml' or run.get('head_branch') != 'main'
            or run.get('event') not in ('schedule', 'workflow_dispatch')):
        raise ValueError('attempt run binding mismatch')
    return run


@phase('claim')
def push_claim(version, base, number, ref):
    if (os.environ.get('GITHUB_REPOSITORY') != REPOSITORY
            or os.environ.get('GITHUB_REF') != 'refs/heads/main'
            or not re.fullmatch(r'[1-9][0-9]*', os.environ.get('GITHUB_RUN_ID', ''))):
        raise ValueError('claim requires this repository main Actions run')
    if command('git', 'ls-remote', '--refs', 'origin', 'refs/heads/main').split() != [base, 'refs/heads/main']:
        raise ValueError('main moved before claim')
    command(sys.executable, 'scripts/publication_gate.py', 'verify', label='claim gate')
    # A tiny, gated commit records the owning run without changing any source.
    # Immutable numbered tags provide an atomic slot, including concurrent claims.
    identity = 'github-actions[bot]'
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_AUTHOR_NAME': identity, 'GIT_COMMITTER_NAME': identity,
           'GIT_AUTHOR_EMAIL': '41898282+github-actions[bot]@users.noreply.github.com',
           'GIT_COMMITTER_EMAIL': '41898282+github-actions[bot]@users.noreply.github.com'}
    body = json.dumps(dict(version=version, base=base, attempt=number,
                           run=int(os.environ['GITHUB_RUN_ID'])), sort_keys=True)
    result = subprocess.run(['git', 'commit-tree', base + '^{tree}', '-p', base, '-m', body],
                            env=env, capture_output=True, text=True, timeout=120, check=True)
    value = result.stdout.strip()
    # Authentication exists only in this process tree, never checkout config.
    if os.environ.get('GH_TOKEN'):
        auth = base64.b64encode(('x-access-token:' + os.environ['GH_TOKEN']).encode()).decode()
        env.update(GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='http.https://github.com/.extraheader',
                   GIT_CONFIG_VALUE_0='AUTHORIZATION: basic ' + auth)
    result = subprocess.run(['git', 'push', '--porcelain', 'origin', value + ':' + ref],
                            env=env, capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise ProbeDiagnostic('claim rejected or uncertain; do not retry this write')
    return any(line.startswith('*\t') and line.split('\t')[1].endswith(':' + ref)
               for line in result.stdout.splitlines())


# The release target is immutable even when a new main push re-verifies it.
# Only credit the last first-parent packaging change, never a probe-only run.
VERIFICATION_STEPS = {
    'prepare': ('Prepare candidate without publishing it',),
    'Build static ARM64 Linux tarball': ('Build and verify static binaries',),
    'Build once and prepare both release formats': (
        'Import verified build artifacts', 'Run ./.github/actions/build-release'),
    'Publish combined release': ('Publish or verify artifacts and refresh GitHub Latest',),
    'Verify fresh release import / install-smoke': ('Import and validate the expected release output',),
    **{'Verify public native download on ' + runner:
       ('Download, verify, and smoke-test the published release',)
       for runner in ('ubuntu-24.04', 'ubuntu-24.04-arm')},
}


def public_evidence(path):
    return json.loads(command('curl', '--disable', '--silent', '--show-error', '--fail',
                              '--proto', '=https', '--connect-timeout', '5', '--max-time', '20',
                              f'https://api.github.com/repos/{REPOSITORY}/{path}'))


def verified_attempt(run, sha, release):
    number, attempt = run['id'], run['run_attempt']
    if (type(number) is not int or number <= 0 or type(attempt) is not int or attempt <= 0
            or run['repository']['full_name'] != REPOSITORY or run['head_branch'] != 'main'
            or run['event'] != 'push' or run['path'] != '.github/workflows/update.yml'
            or run['head_sha'] != sha or run['status'] != 'completed' or run['conclusion'] != 'success'):
        return False
    result = public_evidence(f'actions/runs/{number}/attempts/{attempt}/jobs?per_page=100')
    jobs = result['jobs']
    if len(jobs) != result['total_count']:
        return False
    for name, steps in VERIFICATION_STEPS.items():
        matches = [j for j in jobs if j['name'] == name]
        if len(matches) != 1:
            return False
        job = matches[0]
        if (job['run_id'] != number or job['run_attempt'] != attempt or job['head_sha'] != sha
                or job['status'] != 'completed' or job['conclusion'] != 'success'
                or sum(s['status'] == 'completed' and s['conclusion'] == 'success'
                       for s in job['steps'] if s['name'] in steps) != 1):
            return False
        if name == 'Publish combined release':
            # Reject later edits, reuploads and replacements. Only reuse a
            # pre-existing inventory, not one assembled during this job.
            start = datetime.fromisoformat(job['started_at'])
            if any(datetime.fromisoformat(t) >= start for t in
                   [release['published_at'], release['updated_at'],
                    *(a['updated_at'] for a in release['assets'])]):
                return False
    return True


def reverified_push(release, version, base):
    if not complete_release(release, version, base):
        return False
    paths = ['.', *(':(top,exclude,literal)' + path for path in NON_PACKAGING_FILES)]
    sha = command('git', 'log', '-1', '--first-parent', '--format=%H', base, '--', *paths).strip()
    if sha == base or not re.fullmatch('[a-f0-9]{40}', sha):
        return False
    if command('git', 'diff', '--no-renames', '--ignore-submodules=none', '--name-only',
               '-z', sha, base, '--', *paths):
        return False
    if command('git', 'merge-base', release['target_commitish'], sha).strip() != release['target_commitish']:
        return False
    try:
        runs = public_evidence('actions/workflows/update.yml/runs?event=push&branch=main&head_sha=' + sha)
        if runs['total_count'] != 1 or len(runs['workflow_runs']) != 1:
            return False
        if not verified_attempt(runs['workflow_runs'][0], sha, release):
            return False
        # The publisher selects a bundle by version and derivation. Without
        # authenticated logs, ambiguous same-version revisions cannot be credited.
        candidates = []
        for page in range(1, 6):
            batch = public_evidence(f'releases?per_page=100&page={page}')
            if not isinstance(batch, list) or len(batch) > 100:
                return False
            candidates.extend(r for r in batch if published(r)
                              and r['tag_name'].startswith('bundle-codex-v' + version + '-'))
            if len(batch) < 100:
                return candidates == [release]
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        print('Cannot verify earlier packaging push, retaining build', file=sys.stderr)
    return False


def probe(event, version='', retry=False, claim=False):
    if event != 'workflow_dispatch' and (version or retry):
        raise ValueError('version and retry require a manual dispatch')
    if retry and not version:
        raise ValueError('retry requires an explicit stable version')
    if version and not re.fullmatch(VERSION, version):
        raise ValueError('version must be a stable semantic version')
    base = command('git', 'rev-parse', 'HEAD').strip()
    def decision(build, reason):
        return dict(build=build, version=version, base=base, reason=reason)
    with phase('manifest'):
        pinned = json.loads((ROOT / 'build.json').read_text())['default_version']
        if not isinstance(pinned, str) or not re.fullmatch(VERSION, pinned):
            raise ValueError('invalid manifest version')
    if event == 'push':
        version = pinned
        latest = public_latest()
        if complete_release(latest, version, base, push=True):
            return decision(False, 'published-inputs-unchanged')
        if reverified_push(latest, version, base):
            return decision(False, 'packaging-push-verified')
        return decision(True, 'packaging-push')
    if version:
        release = api(f'repos/openai/codex/releases/tags/rust-v{version}', 'upstream release metadata')
        if not published(release) or release.get('tag_name') != 'rust-v' + version:
            raise ProbeDiagnostic('requested upstream release is not published stable')
    else:
        versions = [match[1] for release in discover_releases()
                    if published(release) and isinstance(release.get('tag_name'), str)
                    and (match := STABLE.fullmatch(release['tag_name']))]
        if not versions:
            raise ProbeDiagnostic('no published stable upstream release')
        numeric = lambda value: tuple(map(int, value.split('.')))
        version = max(versions, key=numeric)
        if numeric(version) < numeric(pinned):
            return decision(False, 'older-than-pin')
    # A push can fail after merging a new patch for an already published
    # stable. Only the checked-in version has local inputs we can compare.
    latest_checked = False
    reason = 'new-stable'
    for release in releases(REPOSITORY):
        if not published(release):
            continue
        with phase('patched release fields'):
            match = PUBLISHED.fullmatch(release.get('tag_name', ''))
        if not match or match[1] != version:
            continue
        if version != pinned:
            return decision(False, 'already-published')
        if not latest_checked:
            latest = api(f'repos/{REPOSITORY}/releases/latest', 'patched Latest')
            if not published(latest) or not isinstance(latest.get('tag_name'), str):
                raise ProbeDiagnostic('invalid Latest release')
            if complete_release(latest, version, base):
                return decision(False, 'already-published')
            latest_checked = True
        if complete_release(release, version, base):
            raise LatestConflict(release['tag_name'], latest['tag_name'])
        reason = 'unpublished-inputs'
    prefix, entries = attempts(version, base)
    if entries:
        run = previous_run(entries[-1], version, base)
        if run.get('status') != 'completed':
            return decision(False, 'attempt-still-active')
        if not retry:
            if len(entries) >= 2:
                return decision(False, 'automatic-attempts-exhausted')
            if run.get('conclusion') == 'cancelled':
                return decision(False, 'cancelled-requires-retry')
            if run.get('conclusion') not in ('failure', 'timed_out', 'startup_failure'):
                return decision(False, 'attempt-needs-review')
            updated = datetime.fromisoformat(run['updated_at'].replace('Z', '+00:00'))
            if (datetime.now(timezone.utc) - updated).total_seconds() < 1800:
                return decision(False, 'recovery-cooldown')
    number = len(entries) + 1
    if claim and not push_claim(version, base, number, prefix + str(number)):
        return decision(False, 'already-claimed')
    return decision(True, 'explicit-retry' if retry else 'bounded-recovery' if entries else reason)


class LatestConflict(ValueError):
    def __init__(self, matching, latest):
        def label(tag):
            return tag if isinstance(tag, str) and len(tag) <= 128 and PUBLISHED.fullmatch(tag) else 'unrecognized'
        super().__init__(f'Latest needs reconciliation: matching={label(matching)} latest={label(latest)}. No build authorized.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--event', choices=('push', 'schedule', 'workflow_dispatch'), required=True)
    parser.add_argument('--version', default='')
    parser.add_argument('--retry', action='store_true')
    parser.add_argument('--claim', action='store_true', help='record an attempt using the installed Git hook')
    parser.add_argument('--output', type=Path, help='append validated GitHub job outputs')
    args = parser.parse_args()
    try:
        result = probe(args.event, args.version, args.retry, args.claim)
        print(json.dumps(result, sort_keys=True))
        if args.output:
            with phase('job output'), args.output.open('a') as output:
                output.write(f'build={str(result["build"]).lower()}\nversion={result["version"]}\nbase={result["base"]}\n')
    except PushMetadataError as error:
        print(f'public Latest: {error}; no build authorized', file=sys.stderr)
        return 1
    except ProbeDiagnostic as error:
        print(f'{error}; no build authorized', file=sys.stderr)
        return 1
    except LatestConflict as conflict:
        print(conflict, file=sys.stderr)
        return 1
    except (ValueError, OSError, subprocess.SubprocessError):
        print('release probe failed; no build authorized', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
