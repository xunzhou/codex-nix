#!/usr/bin/env python3
"""Exercise the stable CLI against a local origin and read-only API fixtures."""
import json
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
BOT = 'github-actions[bot]'
EMAIL = '41898282+github-actions[bot]@users.noreply.github.com'


def release(tag, prerelease=False, draft=False):
    return dict(tag_name=tag, prerelease=prerelease, draft=draft)


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.origin = self.root / 'origin.git'
        self.repo.mkdir()
        for path in ('scripts/probe-update.py', 'scripts/release_listing.py', 'scripts/publication_gate.py', '.githooks/pre-push', 'build.json'):
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / path, target)
        manifest = self.repo / 'build.json'
        config = json.loads(manifest.read_text())
        config['default_version'] = '0.172.0'
        manifest.write_text(json.dumps(config))
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        gh = self.bin / 'gh'
        gh.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
if sys.argv[1:4] == ['api', 'graphql', '-f'] and sys.argv[4].startswith('query=query {'):
    path = 'graphql'
else:
    assert sys.argv[1:4] == ['api', '--method', 'GET'], 'unexpected API write'
    path = sys.argv[4]
fixtures = json.loads(Path(os.environ['PROBE_FIXTURE']).read_text())
with Path(os.environ['PROBE_CALLS']).open('a') as stream:
    stream.write(path + '\\n')
if path not in fixtures:
    sys.exit(1)
value = fixtures[path]
if isinstance(value, dict) and '__stderr' in value:
    sys.exit(value['__stderr'])
if isinstance(value, dict) and '__raw' in value:
    print(value['__raw'])
    sys.exit(0)
if isinstance(value, dict) and '__http_error' in value:
    print('HTTP ' + str(value['__http_error']), file=sys.stderr)
    fixtures[path] = value['then']
    Path(os.environ['PROBE_FIXTURE']).write_text(json.dumps(fixtures))
    sys.exit(1)
print(json.dumps(value))
''')
        gh.chmod(0o755)
        self.env = {**os.environ, 'PATH': str(self.bin) + ':' + os.environ['PATH'],
                    'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
                    'GIT_AUTHOR_NAME': BOT, 'GIT_COMMITTER_NAME': BOT,
                    'GIT_AUTHOR_EMAIL': EMAIL, 'GIT_COMMITTER_EMAIL': EMAIL,
                    'PROBE_FIXTURE': str(self.root / 'fixture.json'),
                    'PROBE_CALLS': str(self.root / 'calls'), 'GITHUB_RUN_ID': '101',
                    'GITHUB_REPOSITORY': 'xunzhou/codex-nix', 'GITHUB_REF': 'refs/heads/main'}
        self.git('init', '-q')
        self.git('add', '.')
        self.git('commit', '-qm', 'Fixture base')
        subprocess.run(['git', 'init', '--bare', '-q', str(self.origin)], check=True)
        self.git('remote', 'add', 'origin', str(self.origin))
        self.git('push', '-q', 'origin', 'HEAD:refs/heads/main')
        subprocess.run([sys.executable, 'scripts/publication_gate.py', 'install'], cwd=self.repo,
                       env=self.env, capture_output=True, check=True)
        self.fixtures = {'repos/openai/codex/releases?per_page=100': [release('rust-v0.173.0')],
                         'repos/xunzhou/codex-nix/releases?per_page=100&page=1': []}
        self.fixtures['repos/openai/codex/releases/tags/rust-v0.173.0'] = release('rust-v0.173.0')
        self.run_status()
        self.save()

    def run_status(self, status='in_progress', conclusion=None, minutes=60, run=101):
        self.fixtures[f'repos/xunzhou/codex-nix/actions/runs/{run}'] = dict(id=run,
            repository={'full_name': 'xunzhou/codex-nix'}, path='.github/workflows/update.yml',
            head_branch='main', event='schedule', status=status, conclusion=conclusion,
            updated_at=(datetime.now(timezone.utc)-timedelta(minutes=minutes)).isoformat())
        self.save()

    def save(self):
        (self.root / 'fixture.json').write_text(json.dumps(self.fixtures))

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.repo, env=self.env, stderr=subprocess.PIPE).decode()

    def run_probe(self, *args, success=True):
        result = subprocess.run([sys.executable, 'scripts/probe-update.py', *args],
                                cwd=self.repo, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0 if success else 1, result.stderr)
        return json.loads(result.stdout) if success else result

    def test_duplicate_delivery_claims_once_with_real_hook_and_origin(self):
        for expected in (True, False, False):
            result = self.run_probe('--event', 'schedule', '--claim')
            self.assertEqual(result['build'], expected)
        refs = self.git('ls-remote', '--refs', 'origin').splitlines()
        self.assertEqual(len(refs), 2)
        self.assertTrue(any('-attempt-1' in line for line in refs))
        self.assertEqual(len(set(line.split()[0] for line in refs)), 2)
        tag = next(line.split()[0] for line in refs if '-attempt-1' in line)
        self.assertEqual(self.git('rev-parse', tag + '^{tree}'), self.git('rev-parse', 'HEAD^{tree}'))

    def test_concurrent_deliveries_cannot_start_two_builds(self):
        processes = [subprocess.Popen([sys.executable, 'scripts/probe-update.py',
                     '--event', 'schedule', '--claim'], cwd=self.repo, env=self.env,
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
        builds = 0
        for process in processes:
            stdout, stderr = process.communicate(timeout=30)
            self.assertIn(process.returncode, (0, 1), stderr)
            if process.returncode == 0:
                builds += json.loads(stdout)['build']
        self.assertEqual(builds, 1)

    def test_uncertain_write_fails_closed_then_reconciles_without_retry(self):
        real_git = shutil.which('git')
        wrapper = self.bin / 'git'
        wrapper.write_text(f"#!/bin/sh\n{real_git} \"$@\"\nresult=$?\nif [ \"$1\" = push ]; then exit 1; fi\nexit \"$result\"\n")
        wrapper.chmod(0o755)
        self.run_probe('--event', 'schedule', '--claim', success=False)
        self.assertEqual(self.run_probe('--event', 'schedule', '--claim')['reason'], 'attempt-still-active')
        self.assertEqual(len(self.git('ls-remote', '--refs', 'origin').splitlines()), 2)
        wrapper.unlink()
        self.run_status('completed', 'failure')
        self.env['GITHUB_RUN_ID'] = '102'
        self.assertTrue(self.run_probe('--event', 'schedule', '--claim')['build'])

    def test_already_published_never_claims_or_builds_even_on_retry(self):
        self.fixtures['repos/xunzhou/codex-nix/releases?per_page=100&page=1'] = [
            release('bundle-codex-v0.173.0-' + 'a' * 16 + '-' + 'b' * 16)]
        self.save()
        self.assertEqual(self.run_probe('--event', 'schedule', '--claim')['reason'], 'already-published')
        self.assertFalse(self.run_probe('--event', 'workflow_dispatch', '--version', '0.173.0', '--retry', '--claim')['build'])
        self.assertEqual(len(self.git('ls-remote', '--refs', 'origin').splitlines()), 1)

    def push_fixture(self, *, packaged_recipe=False):
        """Populate the offline origin with a release built from a known source commit."""
        for key in ('GH_TOKEN', 'GITHUB_TOKEN'):
            self.env.pop(key, None)
        installer = self.repo / 'scripts/install-source-codex.py'
        shutil.copy2(ROOT / 'scripts/install-source-codex.py', installer)
        version = '0.172.0'
        manifest = self.repo / 'build.json'
        config = json.loads(manifest.read_text())
        if packaged_recipe:
            config = json.loads((ROOT / 'build.json').read_text())
            version = config['default_version']
            for patch in config['releases'][version]['patches']:
                target = self.repo / 'patches' / patch
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / 'patches' / patch, target)
        else:
            profile = next(iter(config['profiles']))
            config['releases'] = {version: {'profile': profile, 'patches': []}}
        manifest.write_text(json.dumps(config))
        self.git('add', '.')
        self.git('commit', '-qm', 'Published packaging inputs')
        base = self.git('rev-parse', 'HEAD').strip()
        tag = 'codex-v' + version + '-' + 'a' * 16 + '-' + 'b' * 16
        # Import into a local bare origin. No remote GitHub access is used in these fixtures.
        subprocess.run(['git', '--git-dir', str(self.origin), 'fetch', '-q', str(self.repo),
                        f'{base}:refs/tags/bundle-{tag}'], check=True)
        native = runpy.run_path(str(installer))
        recipe = native['load_recipe'](manifest, version)
        names = [f'codex-{tag}-{suffix}' for suffix in ('manifest.json', 'SHA256SUMS', 'x86_64-linux.nar.zst')]
        patches = [self.repo / 'patches' / name for name in recipe['patches']]
        for machine in ('x86_64', 'aarch64'):
            key = native['recipe_key'](recipe, patches, version, machine=machine)
            names.extend([f'codex-native-{key}-linux-{machine}.tar.gz', f'codex-recipe-{key}.tar.gz'])
        assets = [dict(name=name, state='uploaded', size=20, digest='sha256:' + 'c' * 64) for name in names]
        self.complete = dict(release('bundle-' + tag), target_commitish=base,
                             published_at='2026-01-01T00:00:00Z', assets=assets)
        self.env['PYTHONDONTWRITEBYTECODE'] = '1'
        self.env['PUSH_REPLY'] = json.dumps(self.complete)
        self.env['PUSH_HTTP_STATUS'] = '200'
        self.env['PUSH_GETS'] = str(self.root / 'push-gets')
        curl = self.bin / 'curl'
        curl.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
urls = [arg for arg in args if arg.startswith('https://')]
assert not any(os.getenv(key) for key in ('GH_TOKEN', 'GITHUB_TOKEN'))
if 'EVIDENCE' in os.environ and not urls[0].endswith('/releases/latest'):
    assert args[0] == '--disable' and '--fail' in args
    path = urls[0].removeprefix('https://api.github.com/repos/xunzhou/codex-nix/')
    print(json.dumps(json.loads(os.environ['EVIDENCE'])[path]))
    sys.exit()
assert urls == ['https://api.github.com/repos/xunzhou/codex-nix/releases/latest']
assert args[0] == '--disable'
assert all(arg in ('--disable', '--silent', '--show-error', '--proto', '--connect-timeout',
                   '--max-time', '--write-out') for arg in args if arg.startswith('-'))
assert not any(os.getenv(key) for key in ('GH_TOKEN', 'GITHUB_TOKEN'))
with Path(os.environ['PUSH_GETS']).open('a') as log:
    print(urls[0], file=log)
if os.getenv('PUSH_CURL_EXIT'):
    sys.exit(int(os.environ['PUSH_CURL_EXIT']))
print(os.environ['PUSH_REPLY'])
print(os.environ['PUSH_HTTP_STATUS'], end='')
''')
        curl.chmod(0o755)

    def test_diagnostic_only_push_with_packaged_recipes(self):
        self.push_fixture(packaged_recipe=True)
        self.commit_push_change('scripts/probe-update.py', 'tests/update-probe.py')
        self.assertEqual(self.run_probe('--event', 'push')['reason'], 'published-inputs-unchanged')
        for recipe in [a for a in self.complete['assets'] if a['name'].startswith('codex-recipe-')]:
            incomplete = dict(self.complete, assets=[a for a in self.complete['assets'] if a != recipe])
            self.env['PUSH_REPLY'] = json.dumps(incomplete)
            self.assertTrue(self.run_probe('--event', 'push')['build'])
        self.env['PUSH_REPLY'] = json.dumps(self.complete)
        self.commit_push_change('package.nix')
        self.assertTrue(self.run_probe('--event', 'push')['build'])

    def commit_push_change(self, *paths):
        for path in paths:
            file = self.repo / path
            file.parent.mkdir(parents=True, exist_ok=True)
            with file.open('a') as stream:
                stream.write('\n# fixture change\n')
        self.git('add', '--', *paths)
        self.git('commit', '-qm', 'Change ' + ', '.join(paths))

    def check_push(self, *, build, status='200', body=None, success=True):
        refs = self.git('ls-remote', '--refs', 'origin')
        self.env['PUSH_HTTP_STATUS'] = status
        self.env['PUSH_REPLY'] = body if body is not None else json.dumps(self.complete)
        gets = Path(self.env['PUSH_GETS'])
        gets.unlink(missing_ok=True)
        output = self.root / 'push-outputs'
        output.unlink(missing_ok=True)
        result = self.run_probe('--event', 'push', '--claim', '--output', str(output), success=success)
        if success:
            self.assertEqual(result['build'], build, result)
            self.assertEqual(result['version'], '0.172.0')
            self.assertEqual(result['base'], self.git('rev-parse', 'HEAD').strip())
            self.assertIn(f'build={str(build).lower()}\n', output.read_text())
        else:
            self.assertFalse(output.exists())
        self.assertEqual(len(gets.read_text().splitlines()), 1)
        self.assertFalse((self.root / 'calls').exists(), 'push invoked authenticated gh API')
        self.assertEqual(self.git('ls-remote', '--refs', 'origin'), refs)
        return result

    def test_reverified_packaging_push(self):
        self.push_fixture()
        self.commit_push_change('.github/workflows/update.yml', '.github/actions/cargo-dependency-cache/action.yml')
        sha = self.git('rev-parse', 'HEAD').strip()
        self.commit_push_change('scripts/probe-update.py', 'tests/update-probe.py')
        self.complete['updated_at'] = self.complete['published_at']
        for asset in self.complete['assets']:
            asset['updated_at'] = self.complete['published_at']
        run = dict(id=250, run_attempt=2, repository=dict(full_name='xunzhou/codex-nix'),
                   head_branch='main', head_sha=sha, path='.github/workflows/update.yml',
                   event='push', status='completed', conclusion='success')
        required = runpy.run_path(str(ROOT / 'scripts/probe-update.py'))['VERIFICATION_STEPS']
        passed = dict(status='completed', conclusion='success')
        jobs = [dict(name=name, run_id=250, run_attempt=2, head_sha=sha, **passed,
                     started_at='2026-01-02T00:00:00Z', steps=[dict(name=steps[0], **passed)])
                for name, steps in required.items()]

        def check(build, *, candidate=run, results=jobs, releases=None):
            replies = {
                'actions/workflows/update.yml/runs?event=push&branch=main&head_sha=' + sha:
                    dict(total_count=1, workflow_runs=[candidate]),
                'actions/runs/250/attempts/2/jobs?per_page=100':
                    dict(total_count=len(results), jobs=results),
                'releases?per_page=100&page=1': releases or [self.complete],
            }
            self.env['EVIDENCE'] = json.dumps(replies)
            self.check_push(build=build)

        check(False)
        check(True, results=[])
        for i in range(len(jobs)):
            with self.subTest(job=jobs[i]['name']):
                check(True, results=jobs[:i] + jobs[i+1:])
        check(True, results=jobs + jobs[:1])
        check(True, results=[dict(jobs[0], run_attempt=1)] + jobs[1:])
        check(True, results=[dict(jobs[0], steps=[])] + jobs[1:])
        for change in (dict(head_sha='0' * 40), dict(event='pull_request'), dict(status='in_progress'),
                       dict(conclusion='failure'), dict(head_branch='topic')):
            check(True, candidate=dict(run, **change))
        check(True, releases=[self.complete, dict(self.complete, tag_name=self.complete['tag_name'][:-1]+'c')])
        self.complete['assets'][0]['updated_at'] = '2026-01-03T00:00:00Z'
        check(True)
        self.complete['assets'][0]['updated_at'] = self.complete['published_at']
        self.commit_push_change('scripts/publish-release.py')
        check(True)
        self.commit_push_change('scripts/route-release.py')
        check(True)
        self.commit_push_change('package.nix')
        check(True)

    def test_published_route_only_push_skips_without_claim(self):
        self.push_fixture()
        self.commit_push_change('scripts/route-release.py', 'tests/route-release.py')
        self.check_push(build=False)

    def test_packaging_change_anywhere_since_published_source_builds(self):
        self.push_fixture()
        self.commit_push_change('flake.nix')
        self.commit_push_change('scripts/route-release.py')
        self.check_push(build=True)

    def test_release_script_change_builds_even_for_complete_release(self):
        self.push_fixture()
        self.commit_push_change('scripts/publish-release.py')
        self.check_push(build=True)

    def test_unpublished_or_incomplete_release_still_builds_on_routing_push(self):
        self.push_fixture()
        self.commit_push_change('scripts/route-release.py')
        self.check_push(build=True, status='404', body='{"message":"Not Found"}')
        for missing in range(len(self.complete['assets'])):
            with self.subTest(missing=missing):
                partial = self.complete['assets'].copy()
                partial.pop(missing)
                self.check_push(build=True, body=json.dumps(dict(self.complete, assets=partial)))

    def test_release_without_matching_source_tag_cannot_skip(self):
        self.push_fixture()
        self.commit_push_change('scripts/route-release.py')
        reported = dict(self.complete, target_commitish=self.git('rev-parse', 'HEAD').strip())
        self.check_push(build=True, body=json.dumps(reported))

    def test_only_complete_current_recipe_authorizes_skip(self):
        self.push_fixture()
        self.commit_push_change('scripts/route-release.py')
        previous = dict(self.complete['assets'][-1], name='codex-recipe-0.172.0-' + 'd' * 64 + '.tar.gz')
        cases = [
            (self.complete['assets'] + [previous], False),
            (self.complete['assets'][:-1] + [previous], True),
            (self.complete['assets'] + [dict(previous, name='unexpected.zip')], True),
            ([dict(self.complete['assets'][0], digest='unknown')] + self.complete['assets'][1:], True),
        ]
        for assets, build in cases:
            with self.subTest(last=assets[-1]['name'], count=len(assets), build=build):
                self.check_push(build=build, body=json.dumps(dict(self.complete, assets=assets)))

    def test_different_pinned_version_still_builds(self):
        self.push_fixture()
        self.commit_push_change('scripts/route-release.py')
        tag = self.complete['tag_name'].replace('0.172.0', '0.171.0')
        self.check_push(build=True, body=json.dumps(dict(self.complete, tag_name=tag)))

    def test_unreadable_push_metadata_fails_closed(self):
        self.push_fixture()
        self.commit_push_change('scripts/route-release.py')
        for status, body, label in [('200', 'private', 'invalid JSON'), ('403', 'private', 'HTTP 403'),
                                    ('429', '{}', 'HTTP 429'), ('private', '{}', 'HTTP unknown'),
                                    ('200', '[]', 'invalid release fields')]:
            with self.subTest(status=status):
                result = self.check_push(build=False, status=status, body=body, success=False)
                self.assertEqual(result.stderr.strip(), f'public Latest: {label}; no build authorized')
        self.env['PUSH_CURL_EXIT'] = '18'
        result = self.check_push(build=False, success=False)
        self.assertIn('curl exit 18', result.stderr)

    def test_read_only_preflight_and_explicit_failed_attempt_retry(self):
        self.assertTrue(self.run_probe('--event', 'schedule')['build'])
        self.assertEqual(len(self.git('ls-remote', '--refs', 'origin').splitlines()), 1)
        self.run_probe('--event', 'schedule', '--claim')
        self.run_status('completed', 'failure')
        self.env['GITHUB_RUN_ID'] = '102'
        self.assertTrue(self.run_probe('--event', 'workflow_dispatch', '--version', '0.173.0', '--retry', '--claim')['build'])
        self.run_probe('--event', 'workflow_dispatch', '--retry', success=False)
        self.run_probe('--event', 'schedule', '--retry', success=False)

    def test_cancelled_run_requires_explicit_retry(self):
        self.run_probe('--event', 'schedule', '--claim')
        self.run_status('completed', 'cancelled')
        self.env['GITHUB_RUN_ID'] = '102'
        self.assertEqual(self.run_probe('--event', 'schedule', '--claim')['reason'], 'cancelled-requires-retry')
        self.assertEqual(len(self.git('ls-remote', '--refs', 'origin').splitlines()), 2)
        retry = self.run_probe('--event', 'workflow_dispatch', '--version', '0.173.0', '--retry', '--claim')
        self.assertEqual(retry['reason'], 'explicit-retry')

    def test_success_without_a_release_requires_review(self):
        self.run_probe('--event', 'schedule', '--claim')
        self.run_status('completed', 'success')
        self.assertEqual(self.run_probe('--event', 'schedule', '--claim')['reason'], 'attempt-needs-review')

    def test_failure_recovers_once_after_cooldown_then_requires_retry(self):
        self.run_probe('--event', 'schedule', '--claim')
        self.run_status('completed', 'failure', minutes=5)
        self.assertEqual(self.run_probe('--event', 'schedule')['reason'], 'recovery-cooldown')
        self.run_status('completed', 'failure')
        self.env['GITHUB_RUN_ID'] = '102'
        self.assertEqual(self.run_probe('--event', 'schedule', '--claim')['reason'], 'bounded-recovery')
        self.run_status('completed', 'failure', run=102)
        self.assertEqual(self.run_probe('--event', 'schedule')['reason'], 'automatic-attempts-exhausted')
        self.env['GITHUB_RUN_ID'] = '103'
        self.assertTrue(self.run_probe('--event', 'workflow_dispatch', '--version', '0.173.0', '--retry', '--claim')['build'])

    def test_repaired_main_gets_new_budget_and_exact_base(self):
        self.run_probe('--event', 'schedule', '--claim')
        self.run_status('completed', 'failure')
        self.git('commit', '--allow-empty', '-qm', 'Repair fixture')
        self.git('push', 'origin', 'HEAD:refs/heads/main')
        result = self.run_probe('--event', 'schedule', '--claim')
        self.assertEqual(result['reason'], 'new-stable')
        self.assertEqual(result['base'], self.git('rev-parse', 'HEAD').strip())

    def test_running_unknown_or_missing_run_cannot_be_retried(self):
        self.run_probe('--event', 'schedule', '--claim')
        for status in ('queued', 'in_progress', 'waiting', 'unknown'):
            self.run_status(status)
            self.assertFalse(self.run_probe('--event', 'workflow_dispatch', '--version', '0.173.0', '--retry')['build'])
        self.run_status('completed', 'action_required')
        self.assertEqual(self.run_probe('--event', 'schedule')['reason'], 'attempt-needs-review')
        del self.fixtures['repos/xunzhou/codex-nix/actions/runs/101']
        self.save()
        self.run_probe('--event', 'schedule', success=False)

    def test_outputs_bind_the_prepare_checkout_to_observed_base(self):
        output = self.root / 'outputs'
        result = self.run_probe('--event', 'schedule', '--output', str(output))
        self.assertEqual(output.read_text(), f'build=true\nversion=0.173.0\nbase={result["base"]}\n')
        self.assertEqual(result['base'], self.git('rev-parse', 'HEAD').strip())

    def test_another_workflows_status_cannot_authorize_recovery(self):
        self.run_probe('--event', 'schedule', '--claim')
        self.run_status('completed', 'failure')
        self.fixtures['repos/xunzhou/codex-nix/actions/runs/101']['path'] = '.github/workflows/check.yml'
        self.save()
        self.run_probe('--event', 'schedule', '--claim', success=False)
        self.assertEqual(len(self.git('ls-remote', '--refs', 'origin').splitlines()), 2)

    def test_wrong_repository_or_branch_cannot_claim(self):
        for key, value in [('GITHUB_REF', 'refs/heads/topic'), ('GITHUB_REPOSITORY', 'example/fork')]:
            original = self.env[key]
            self.env[key] = value
            self.run_probe('--event', 'schedule', '--claim', success=False)
            self.env[key] = original

    def test_explicit_older_stable_still_supported_but_alpha_rejected(self):
        self.fixtures['repos/openai/codex/releases/tags/rust-v0.171.0'] = release('rust-v0.171.0')
        self.save()
        self.assertEqual(self.run_probe('--event', 'workflow_dispatch', '--version', '0.171.0')['version'], '0.171.0')
        for version in ('0.174.0-alpha.1', '01.2.3', '../bad'):
            self.run_probe('--event', 'workflow_dispatch', '--version', version, success=False)

    def test_transient_metadata_get_retries_but_denial_does_not(self):
        endpoint = 'repos/openai/codex/releases/tags/rust-v0.173.0'
        self.fixtures[endpoint] = {'__http_error': 503, 'then': release('rust-v0.173.0')}
        self.save()
        self.assertTrue(self.run_probe('--event', 'workflow_dispatch', '--version', '0.173.0')['build'])
        self.assertEqual((self.root / 'calls').read_text().count(endpoint), 2)
        (self.root / 'calls').unlink()
        self.fixtures[endpoint] = {'__http_error': 403, 'then': release('rust-v0.173.0')}
        self.save()
        self.run_probe('--event', 'workflow_dispatch', '--version', '0.173.0', success=False)
        self.assertEqual((self.root / 'calls').read_text().count(endpoint), 1)

    def test_metadata_failure_or_prerelease_fails_closed(self):
        for data in ({}, {'repos/openai/codex/releases?per_page=100': [release('rust-v0.173.0', prerelease=True)]}):
            self.fixtures = data
            self.save()
            self.run_probe('--event', 'schedule', '--claim', success=False)
            self.assertEqual(len(self.git('ls-remote', '--refs', 'origin').splitlines()), 1)

    def test_denied_marker_push_does_not_authorize_build_or_retry(self):
        hook = self.origin / 'hooks/pre-receive'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
        self.run_probe('--event', 'schedule', '--claim', success=False)
        self.assertEqual(len(self.git('ls-remote', '--refs', 'origin').splitlines()), 1)

    def test_unpublished_checkout_cannot_be_used_as_attempt_marker(self):
        self.git('commit', '--allow-empty', '-qm', 'Unpublished fixture')
        self.run_probe('--event', 'schedule', '--claim', success=False)
        self.assertEqual(len(self.git('ls-remote', '--refs', 'origin').splitlines()), 1)

    def test_uninstalled_gate_blocks_marker(self):
        self.git('config', '--unset', 'core.hooksPath')
        self.run_probe('--event', 'schedule', '--claim', success=False)
        self.assertEqual(len(self.git('ls-remote', '--refs', 'origin').splitlines()), 1)

    def test_highest_numeric_stable_ignores_latest_and_nonstable(self):
        self.fixtures['repos/openai/codex/releases/latest'] = release('rust-v0.172.0')
        self.fixtures['repos/openai/codex/releases?per_page=100'] = [
            release('rust-v0.173.0'), release('rust-v0.99.0'),
            release('rust-v0.174.0-alpha.1', prerelease=True),
            release('rust-v0.175.0', draft=True), release('rust-v0.176.0', prerelease=True),
            None, {}, release('rust-v01.200.0')]
        self.save()
        for event in ('schedule', 'workflow_dispatch'):
            self.assertEqual(self.run_probe('--event', event)['version'], '0.173.0')
        self.assertNotIn('/latest', (self.root / 'calls').read_text())

    def test_small_pages_cross_boundary_and_stop_at_first_hundred(self):
        endpoint = 'repos/openai/codex/releases?per_page=100'
        self.fixtures[endpoint] = {'__http_error': 504, 'then': []}
        for page in range(1, 21):
            self.fixtures[f'repos/openai/codex/releases?per_page=5&page={page}'] = [
                release('rust-v0.171.0')] * 5
        self.fixtures['repos/openai/codex/releases?per_page=5&page=2'][0] = release('rust-v0.173.0')
        self.fixtures['repos/openai/codex/releases?per_page=5&page=21'] = [release('rust-v0.200.0')]
        self.save()
        self.assertEqual(self.run_probe('--event', 'schedule')['version'], '0.173.0')
        calls = (self.root / 'calls').read_text().splitlines()
        self.assertEqual(len(calls), 22)  # one large failure, twenty pages, downstream
        self.assertNotIn('repos/openai/codex/releases?per_page=5&page=21', calls)

    def test_peer_cancel_uses_small_pages(self):
        endpoint = 'repos/openai/codex/releases?per_page=100'
        page = 'repos/openai/codex/releases?per_page=5&page=1'
        self.fixtures[endpoint] = {'__stderr': 'stream error: stream ID 1; CANCEL; received from peer'}
        self.fixtures[page] = [release('rust-v0.173.0')]
        self.save()
        self.assertEqual(self.run_probe('--event', 'schedule')['version'], '0.173.0')
        self.assertEqual((self.root / 'calls').read_text().splitlines()[:2], [endpoint, page])

    def test_compact_schedule_uses_three_reads(self):
        self.published_pin()
        self.env['CODEX_COMPACT_RELEASES'] = '1'
        self.fixtures['graphql'] = {'data': {'repository': {'releases': {'totalCount': 1, 'nodes': [
            {'tagName': 'rust-v0.172.0', 'isDraft': False, 'isPrerelease': False}]}}}}
        self.save()
        self.assertEqual(self.run_probe('--event', 'schedule')['reason'], 'already-published')
        self.assertEqual((self.root / 'calls').read_text().splitlines(), [
            'graphql', 'repos/xunzhou/codex-nix/releases?per_page=100&page=1',
            'repos/xunzhou/codex-nix/releases/latest'])

    def test_compact_partial_response_stops_without_claim(self):
        self.env['CODEX_COMPACT_RELEASES'] = '1'
        self.fixtures['graphql'] = {'errors': ['private'], 'data': {}}
        self.save()
        result = self.run_probe('--event', 'schedule', '--claim', success=False)
        self.assertEqual(result.stderr.strip(), 'upstream GraphQL release list: invalid data or operation failed; no build authorized')
        self.assertEqual((self.root / 'calls').read_text().splitlines(), ['graphql'])

    def test_repeated_peer_cancel_stops_at_page_retry_limit(self):
        endpoint = 'repos/openai/codex/releases?per_page=100'
        page = 'repos/openai/codex/releases?per_page=5&page=1'
        error = {'__stderr': 'stream error: stream ID 17; CANCEL; received from peer'}
        self.fixtures.update({endpoint: error, page: error})
        self.save()
        result = self.run_probe('--event', 'schedule', '--claim', success=False)
        self.assertEqual((self.root / 'calls').read_text().splitlines(), [endpoint, page, page, page])
        self.assertEqual(result.stderr.strip(), 'upstream fallback page 1: peer cancellation; no build authorized')
        self.assertEqual(result.stdout, '')
        self.assertEqual(len(self.git('ls-remote', '--refs', 'origin').splitlines()), 1)

    def test_incomplete_fallback_does_not_claim_from_earlier_page(self):
        self.fixtures['repos/openai/codex/releases?per_page=100'] = {'__http_error': 504, 'then': []}
        self.fixtures['repos/openai/codex/releases?per_page=5&page=1'] = [release('rust-v0.173.0')] * 5
        self.save()
        self.run_probe('--event', 'schedule', '--claim', success=False)
        self.assertEqual(len(self.git('ls-remote', '--refs', 'origin').splitlines()), 1)
        self.assertFalse(any('codex-nix/releases' in p for p in (self.root / 'calls').read_text().splitlines()))

    def test_bad_metadata_and_denial_never_fall_back(self):
        endpoint = 'repos/openai/codex/releases?per_page=100'
        for value in ({'__stderr': 'HTTP 403: stream error: stream ID 1; CANCEL; received from peer'}, {}, None, 'wrong', [release('rust-v0.173.0')] * 101,
                      {'__http_error': 403, 'then': []}):
            self.fixtures[endpoint] = value
            self.save()
            (self.root / 'calls').unlink(missing_ok=True)
            self.run_probe('--event', 'schedule', '--claim', success=False)
            self.assertEqual((self.root / 'calls').read_text().splitlines(), [endpoint])
            self.assertEqual(len(self.git('ls-remote', '--refs', 'origin').splitlines()), 1)

    def test_schedule_api_diagnostics_reveal_only_phase_and_category(self):
        upstream = 'repos/openai/codex/releases?per_page=100'
        fallback = 'repos/openai/codex/releases?per_page=5&page=1'
        patched = 'repos/xunzhou/codex-nix/releases?per_page=100&page=1'
        stable = [release('rust-v0.173.0')]
        for listing, endpoint, reply, expected in (
                (stable, upstream, {'__http_error': '403 private', 'then': []},
                 'upstream release list: HTTP 403'),
                (stable, upstream, {'__http_error': 'private', 'then': []},
                 'upstream release list: command failed'),
                ({'__http_error': 504, 'then': []}, fallback, {'__raw': 'private'},
                 'upstream fallback page 1: invalid JSON'),
                (stable, patched, {'__raw': 'private'}, 'patched release list: invalid JSON')):
            with self.subTest(expected=expected):
                self.fixtures[upstream] = listing
                self.fixtures[endpoint] = reply
                self.save()
                result = self.run_probe('--event', 'schedule', success=False)
                self.assertEqual(result.stdout, '')
                self.assertEqual(result.stderr.strip(), expected + '; no build authorized')

    def test_output_write_and_release_metadata_are_sanitized(self):
        self.published_pin()
        result = self.run_probe('--event', 'schedule', '--output', str(self.root / 'private' / 'out'), success=False)
        self.assertEqual(result.stderr.strip(), 'job output: I/O failure; no build authorized')
        for endpoint, args, phase in (
                ('repos/xunzhou/codex-nix/releases/latest', ['--event', 'schedule'], 'patched Latest'),
                ('repos/openai/codex/releases/tags/rust-v0.172.0',
                 ['--event', 'workflow_dispatch', '--version', '0.172.0'], 'upstream release metadata')):
            self.fixtures[endpoint] = {'__raw': 'private'}
            self.save()
            result = self.run_probe(*args, success=False)
            self.assertEqual(result.stderr.strip(), phase + ': invalid JSON; no build authorized')

    def test_local_phase_diagnostics(self):
        self.env['GITHUB_REF'] = 'private'
        result = self.run_probe('--event', 'schedule', '--claim', success=False)
        self.assertEqual(result.stderr.strip(), 'claim: invalid data or operation failed; no build authorized')
        (self.repo / 'build.json').write_text('private')
        result = self.run_probe('--event', 'schedule', success=False)
        self.assertEqual(result.stderr.strip(), 'manifest: invalid data or operation failed; no build authorized')
        (self.bin / 'git').write_text('#!/bin/sh\necho private >&2\nexit 1\n')
        (self.bin / 'git').chmod(0o755)
        result = self.run_probe('--event', 'schedule', success=False)
        self.assertEqual(result.stderr.strip(), 'Git: command failed; no build authorized')

    def test_older_listing_cannot_downgrade_pin(self):
        self.fixtures['repos/openai/codex/releases?per_page=100'] = [release('rust-v0.171.0')]
        self.save()
        self.assertEqual(self.run_probe('--event', 'schedule', '--claim')['reason'], 'older-than-pin')
        self.assertEqual(len((self.root / 'calls').read_text().splitlines()), 1)
        self.assertEqual(len(self.git('ls-remote', '--refs', 'origin').splitlines()), 1)

    def published_pin(self):
        self.push_fixture()
        self.fixtures['repos/openai/codex/releases?per_page=100'] = [release('rust-v0.172.0')]
        self.fixtures['repos/openai/codex/releases/tags/rust-v0.172.0'] = release('rust-v0.172.0')
        self.fixtures['repos/xunzhou/codex-nix/releases?per_page=100&page=1'] = [self.complete]
        self.fixtures['repos/xunzhou/codex-nix/releases/latest'] = self.complete
        self.save()

    def test_scheduled_patch_repair_uses_existing_bounded_attempts(self):
        self.published_pin()
        self.commit_push_change('patches/test.patch')
        self.git('push', 'origin', 'HEAD:refs/heads/main')
        result = self.run_probe('--event', 'schedule', '--claim')
        self.assertEqual(result['reason'], 'unpublished-inputs')
        self.assertEqual(result['version'], '0.172.0')
        self.assertTrue(result['build'])
        self.assertEqual(self.run_probe('--event', 'schedule', '--claim')['reason'], 'attempt-still-active')
        self.run_status('completed', 'failure', minutes=1)
        self.assertEqual(self.run_probe('--event', 'schedule')['reason'], 'recovery-cooldown')
        self.run_status('completed', 'failure')
        self.env['GITHUB_RUN_ID'] = '102'
        self.assertEqual(self.run_probe('--event', 'schedule', '--claim')['reason'], 'bounded-recovery')
        self.run_status('completed', 'failure', run=102)
        self.assertEqual(self.run_probe('--event', 'schedule')['reason'], 'automatic-attempts-exhausted')
        self.assertTrue(self.run_probe('--event', 'workflow_dispatch', '--version', '0.172.0',
                                       '--retry')['build'])

    def test_same_version_compares_nix_and_native_inputs(self):
        self.published_pin()
        for path in ('flake.lock', 'package.nix', 'scripts/cargo-dependency-seed.py',
                     'tests/patch-coverage.json', 'scripts/install-source-codex.py'):
            with self.subTest(path=path):
                self.commit_push_change(path)
                self.assertEqual(self.run_probe('--event', 'schedule')['reason'], 'unpublished-inputs')
                self.git('revert', '--no-edit', 'HEAD')
                self.assertFalse(self.run_probe('--event', 'schedule')['build'])

    def test_same_version_incomplete_assets_or_mismatched_tag_do_not_suppress_recovery(self):
        self.published_pin()
        key = 'repos/xunzhou/codex-nix/releases?per_page=100&page=1'
        for incomplete in (dict(self.complete, assets=self.complete['assets'][:-1]),
                           dict(self.complete, target_commitish='1' * 40)):
            self.fixtures[key] = [incomplete]
            self.fixtures['repos/xunzhou/codex-nix/releases/latest'] = incomplete
            self.save()
            self.assertTrue(self.run_probe('--event', 'schedule')['build'])
            self.fixtures[key].insert(0, self.complete)
            self.save()
            result = self.run_probe('--event', 'schedule', '--claim', success=False)
            self.assertIn('Latest needs reconciliation', result.stderr)
            self.assertNotIn('-attempt-', self.git('ls-remote', '--refs', 'origin'))

    def test_reverted_recipe_requires_latest_reconciliation_without_claim(self):
        self.published_pin()
        first = self.complete
        self.commit_push_change('patches/test.patch')
        wrong_tag = first['tag_name'].replace('a' * 16, 'd' * 16)
        revision = self.git('rev-parse', 'HEAD').strip()
        subprocess.run(['git', '--git-dir', str(self.origin), 'fetch', '-q', str(self.repo),
                        f'{revision}:refs/tags/{wrong_tag}'], check=True)
        wrong = dict(first, tag_name=wrong_tag, target_commitish=revision,
                     assets=[dict(a, name=a['name'].replace('a' * 16, 'd' * 16))
                             for a in first['assets']])
        self.git('revert', '--no-edit', 'HEAD')
        self.fixtures['repos/xunzhou/codex-nix/releases/latest'] = wrong
        for listing in ([first, wrong], [wrong, first]):
            self.fixtures['repos/xunzhou/codex-nix/releases?per_page=100&page=1'] = listing
            self.save()
            error = self.run_probe('--event', 'schedule', '--claim', success=False)
            self.assertIn('Latest needs reconciliation', error.stderr)
            self.assertNotIn('-attempt-', self.git('ls-remote', '--refs', 'origin'))

            self.assertIn(f"matching={first['tag_name']} latest={wrong_tag}", error.stderr)
        for unsafe in ('invalid', wrong_tag + '\n::error::untrusted', 'x' * 200):
            self.fixtures['repos/xunzhou/codex-nix/releases/latest'] = dict(wrong, tag_name=unsafe)
            self.save()
            error = self.run_probe('--event', 'schedule', '--claim', success=False)
            self.assertEqual(error.stderr.strip(), f"Latest needs reconciliation: matching={first['tag_name']} latest=unrecognized. No build authorized.")

    def test_same_published_version_has_only_three_gets_and_false_job_output(self):
        self.published_pin()
        self.commit_push_change('README.md', 'AGENTS.md', 'PATCHES.md', 'scripts/publish-release.py',
                                'tests/update-probe.py', '.github/workflows/update.yml')
        output = self.root / 'noop-output'
        self.assertFalse(self.run_probe('--event', 'schedule', '--claim', '--output', str(output))['build'])
        self.assertIn('build=false\n', output.read_text())
        self.assertEqual(len((self.root / 'calls').read_text().splitlines()), 3)
        self.assertFalse(Path(self.env['PUSH_GETS']).exists())
        self.assertNotIn('-attempt-', self.git('ls-remote', '--refs', 'origin'))

    def test_large_timeout_uses_small_page_without_retrying_large_request(self):
        import importlib.util
        from unittest.mock import patch
        spec = importlib.util.spec_from_file_location('probe_timeout', ROOT / 'scripts/probe-update.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        small = [release('rust-v0.173.0')]
        with patch.object(module.subprocess, 'run', side_effect=[
                subprocess.TimeoutExpired('gh', 120),
                subprocess.CompletedProcess('gh', 0, json.dumps(small), '')]) as run:
            self.assertEqual(module.upstream_releases(), small)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[1].args[0][-1],
                         'repos/openai/codex/releases?per_page=5&page=1')

    def test_wrong_shape_small_page_fails_closed(self):
        self.fixtures['repos/openai/codex/releases?per_page=100'] = {'__http_error': 504, 'then': []}
        self.fixtures['repos/openai/codex/releases?per_page=5&page=1'] = {}
        self.save()
        self.run_probe('--event', 'schedule', '--claim', success=False)
        self.assertEqual(len((self.root / 'calls').read_text().splitlines()), 2)
        self.assertEqual(len(self.git('ls-remote', '--refs', 'origin').splitlines()), 1)

    def test_draft_release_is_not_publication(self):
        self.fixtures['repos/xunzhou/codex-nix/releases?per_page=100&page=1'] = [
            release('bundle-codex-v0.173.0-' + 'a' * 16 + '-' + 'b' * 16, draft=True)]
        self.save()
        self.assertTrue(self.run_probe('--event', 'schedule')['build'])


if __name__ == '__main__':
    unittest.main()
