#!/usr/bin/env python3
"""Guard one compilation, the combined release inventory, and download checks."""
from pathlib import Path
import os
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = (ROOT / '.github/workflows/update.yml').read_text()
BUILD_ACTION = (ROOT / '.github/actions/build-release/action.yml').read_text()
# Job headers have exactly two spaces; nested YAML and embedded scripts do not.
PARTS = re.split(r'^  ([a-z][a-z0-9-]*):\s*$', WORKFLOW, flags=re.MULTILINE)
JOBS = dict(zip(PARTS[1::2], PARTS[2::2]))


def artifact_names(job, action):
    return set(re.findall(
        rf'uses: actions/{action}-artifact@[^\n]+\n(?:\s+if:[^\n]+\n)?\s+with:\n\s+name: ([^\n]+)', job))


class ReleaseWorkflowTests(unittest.TestCase):
    def test_probe_gates_every_expensive_release_path(self):
        self.assertIn("cron: '7,37 * * * *'", WORKFLOW)
        self.assertIn('needs: probe', JOBS['prepare'])
        self.assertIn("if: needs.probe.outputs.build == 'true'", JOBS['prepare'])
        self.assertIn('REQUESTED_VERSION: ${{ needs.probe.outputs.version }}', JOBS['prepare'])
        self.assertIn('needs: prepare', JOBS['route'])
        self.assertIn('needs: prepare', JOBS['native-arm64'])
        self.assertIn('needs: [prepare, route]', JOBS['nix'])
        self.assertNotIn('Install Nix', JOBS['probe'])
        self.assertIn('scripts/publication_gate.py install', JOBS['probe'])
        self.assertIn('scripts/probe-update.py', JOBS['probe'])
        self.assertIn("CODEX_COMPACT_RELEASES: '1'", JOBS['probe'])
        self.assertIn('--claim', JOBS['probe'])
        self.assertIn('queue: max', WORKFLOW)
        self.assertIn("github.repository == 'xunzhou/codex-nix' && github.ref == 'refs/heads/main'", JOBS['probe'])
        self.assertNotIn('actions/checkout@', JOBS['probe'])
        self.assertEqual(JOBS['probe'].count('GH_TOKEN:'), 1)
        self.assertNotIn('GH_TOKEN', JOBS['probe'].split('name: Check for')[0])
        self.assertIn('ref: ${{ needs.probe.outputs.base }}', JOBS['prepare'])
        self.assertLess(JOBS['prepare'].index('Verify the non-push base is still current'), JOBS['prepare'].index('Install Nix'))

    def test_history_access_is_scoped_to_the_route_step(self):
        self.assertIn('      - tests/patch-coverage.json', WORKFLOW)
        self.assertEqual(WORKFLOW.count('ROUTE_HISTORY_TOKEN:'), 1)
        self.assertIn('ROUTE_HISTORY_TOKEN: ${{ github.token }}', JOBS['route'])
        self.assertIn('actions: read', JOBS['route'])
        self.assertNotIn('write', JOBS['route'])

    def test_compiled_dependency_caches_precede_every_full_build(self):
        update = BUILD_ACTION
        self.assertIn('uses: ./.github/actions/build-release', JOBS['nix'])
        self.assertIn('version: ${{ needs.prepare.outputs.version }}', JOBS['nix'])
        self.assertEqual(update.count("if: runner.environment == 'github-hosted'"), 2)
        self.assertLess(update.index('attribute: releaseDeps'), update.index('attribute: testDeps'))
        self.assertLess(update.index('attribute: testDeps'), update.index('build -L .#codex'))

        check = (ROOT / '.github/workflows/check.yml').read_text()
        parts = re.split(r'^  ([a-z][a-z0-9-]*):\s*$', check.split('jobs:\n', 1)[1], flags=re.MULTILINE)
        jobs = dict(zip(parts[1::2], parts[2::2]))
        self.assertEqual(set(jobs), {'check', 'pr-release', 'pr-tests'})
        for profile, seed, target in [('release', 'releaseDeps', 'prBinaries'),
                                      ('tests', 'testDeps', 'prTests')]:
            relevant = jobs[f'pr-{profile}']
            self.assertIn(f'    name: PR {profile}\n', relevant)
            self.assertIn("    if: github.event_name == 'pull_request'\n", relevant)
            self.assertIn('    needs: check\n', relevant)
            self.assertLess(relevant.index(f'attribute: {seed}'), relevant.index(f'build -L .#codex.{target}'))
            self.assertEqual(relevant.count('uses: ./.github/actions/cargo-dependency-cache'), 1)
        cache = (ROOT / '.github/actions/cargo-dependency-cache/action.yml').read_text()
        self.assertNotIn('restore-keys:', cache)
        self.assertIn('nix-store --check-validity "$output"', cache)
        self.assertEqual(cache.count("steps.output.outputs.local != 'true'"), 2)
        self.assertLess(cache.index('Release transfer space'), cache.index('Realize dependencies'))
        self.assertIn('test "$built" = "$OUTPUT"', cache)
        self.assertRegex(cache, r'actions/cache/restore@[0-9a-f]{40} ')
        self.assertRegex(cache, r'actions/cache/save@[0-9a-f]{40} ')
        self.assertIn('key=codex-deps-v2-${output##*/}', cache)

    def test_native_metadata_token_is_isolated_from_download_and_execution(self):
        job = JOBS['native-download-smoke']
        metadata, smoke = job.split('      - name: Download, verify, and smoke-test the published release', 1)
        self.assertEqual(metadata.count('GITHUB_TOKEN: ${{ github.token }}'), 1)
        self.assertIn("token=os.environ['GITHUB_TOKEN']", metadata)
        self.assertIn("'release-metadata.json').write_text(json.dumps(releases))", metadata)
        self.assertNotIn('client.prepare(', metadata)
        self.assertNotIn('client.download(', metadata)
        self.assertNotIn('subprocess', metadata)
        self.assertNotIn('env:', smoke)
        self.assertNotIn('TOKEN', smoke)
        self.assertNotIn('client.request(', smoke)
        self.assertIn("'release-metadata.json').read_text()", smoke)
        self.assertIn('client.prepare(client.select(releases, version)', smoke)
        self.assertIn('permissions:\n  contents: read', WORKFLOW)

    def test_recovery_upload_requires_successful_scan_on_failure_path(self):
        prepare = JOBS['prepare']
        check = prepare.split('name: Check failed patch replay diagnostics', 1)[1].split(
            'name: Preserve checked patch replay diagnostics', 1)[0]
        self.assertIn("if: failure() && steps.candidate.outcome == 'failure'", check)
        self.assertIn('set -euo pipefail', check)
        self.assertLess(check.index('scripts/publication_gate.py recovery'),
                        check.index("echo 'checked=true'"))
        upload = prepare.split('name: Preserve checked patch replay diagnostics', 1)[1].split(
            'retention-days: 14', 1)[0]
        self.assertIn("if: failure() && steps.recovery.outcome == 'success' && steps.recovery.outputs.checked == 'true'", upload)
        self.assertIn('path: ${{ runner.temp }}/update-failure.json\n', upload)
        self.assertIn('if-no-files-found: error', upload)
        self.assertNotIn('include-hidden-files', prepare)
        self.assertNotIn('continue-on-error', check + upload)

    def test_fresh_update_checks_before_publication(self):
        prepare = JOBS['prepare']
        self.assertLess(prepare.index('python3 tests/publication-gate.py'),
                        prepare.index('name: Prepare candidate without publishing it'))
        self.assertLess(prepare.index('scripts/publication_gate.py bundle'),
                        prepare.index('uses: actions/upload-artifact@'))
        self.assertNotIn('git bundle create', prepare)
        self.assertIn("if: steps.candidate.outputs.changed == 'true'", prepare)
        self.assertIn('bundle --base \"$base_sha\"', prepare)
        for name in ('nix', 'native-arm64', 'publish'):
            self.assertIn("if: needs.prepare.outputs.changed == 'true'", JOBS[name])
            self.assertIn('restore-bundle', JOBS[name])
            self.assertIn('--sha256 \"$BUNDLE_SHA256\"', JOBS[name])
            self.assertIn('test \"$EXPECTED_SHA\" = \"$EXPECTED_BASE\"', JOBS[name])
        publish = JOBS['publish']
        self.assertLess(publish.index('git config --local core.hooksPath .githooks'),
                        publish.index('git push --force-with-lease='))
        self.assertIn('git config --local publication.identity', prepare)
        self.assertIn('git config --local publication.identity', publish)

    def test_one_compilation_exports_both_formats(self):
        self.assertNotIn('native', JOBS)
        self.assertEqual(len(re.findall(r'nix .* build .*\.#codex\b', WORKFLOW + BUILD_ACTION)), 1)
        self.assertNotIn('--build-only', JOBS['nix'] + BUILD_ACTION)
        self.assertIn('--build-only', JOBS['native-arm64'])
        self.assertIn('setup-musl-toolchain.sh aarch64-unknown-linux-musl', JOBS['native-arm64'])
        self.assertIn('runs-on: ubuntu-24.04-arm', JOBS['native-arm64'])
        self.assertEqual(artifact_names(JOBS['native-arm64'], 'upload'), {'release-native-arm64'})
        build = BUILD_ACTION
        self.assertIn('scripts/export-native.py --package result', build)
        self.assertIn('scripts/publish-bundle.sh --prepare-dir', build)
        self.assertEqual(artifact_names(JOBS['nix'], 'upload'), {'release-nix', 'release-native'})
        self.assertIn('tests/static-portability.sh result', build)

    def test_publication_still_requires_complete_asset_pair(self):
        publish = JOBS['publish']
        self.assertRegex(publish, r'needs: \[prepare, nix, native-arm64\]')
        self.assertIn("if: github.ref == 'refs/heads/main'", publish)
        self.assertEqual(artifact_names(publish, 'download'),
                         {'release-source', 'release-nix', 'release-native', 'release-native-arm64'})
        self.assertIn('scripts/publish-release.py --assets', publish)
        self.assertIn('--tag "$CODEX_BUNDLE_TAG"', publish)
        self.assertIn('--output-path "$CODEX_BUNDLE_OUTPUT_PATH"', publish)

    def test_both_fresh_download_checks_remain(self):
        for name in ('install-smoke', 'native-download-smoke'):
            self.assertRegex(JOBS[name], r'needs: \[prepare, publish\]')
        self.assertIn('uses: ./.github/workflows/install-smoke.yml', JOBS['install-smoke'])
        self.assertIn('client.prepare(client.select(releases, version)', JOBS['native-download-smoke'])

    def test_patch_selection_and_memory_headroom_remain(self):
        package = (ROOT / 'package.nix').read_text()
        self.assertIn('doCheck = true;', package)
        self.assertIn('useNextest = true;', package)
        self.assertIn('test(/(^|::|_)esc/)', package)
        self.assertIn('"-p" "codex-core"', package)
        self.assertIn('package(codex-tui)&(', package)
        self.assertIn('test(add_dir_)', package)
        native = (ROOT / 'scripts/install-source-codex.py').read_text()
        self.assertIn('test(/(^|::|_)esc/)', native)
        self.assertNotIn('test(esc)', package + native)
        for selector in ('palette_refresh', 'hook_status_reflows',
                         'running_hooks_fit', 'compaction_status', 'usage_notice',
                         'external_editor_reference'):
            self.assertIn(f'test({selector})', package)
            self.assertIn(f'test({selector})', native)
        self.assertIn('"-p" "codex-config"', package)
        self.assertNotIn('export NIX_BUILD_CORES=', package)
        self.assertIn('cargoTestFlags="--build-jobs $NIX_BUILD_CORES $cargoTestFlags"', package)
        self.assertIn('cores = 1', JOBS['nix'])
        self.assertIn('max-jobs = 1', JOBS['nix'])
        cache = (ROOT / '.github/actions/cargo-dependency-cache/action.yml').read_text()
        self.assertIn('--cores 2 --max-jobs 1', cache)
        self.assertNotIn('"--test-threads', package)
        self.assertIn('pkgs.pkgsStatic.callPackage ./package.nix', (ROOT / 'flake.nix').read_text())
        for name in ('update', 'check'):
            workflow = (ROOT / f'.github/workflows/{name}.yml').read_text()
            self.assertIn('bash scripts/setup-build-swap.sh', workflow)
            self.assertIn('apt-get install -y bubblewrap', workflow)
            self.assertIn('--command python3 tests/nextest-flags.py', BUILD_ACTION if name == 'update' else workflow)

    def test_arm64_limits_concurrent_links_and_provisions_swap(self):
        arm = JOBS['native-arm64']
        self.assertIn("CARGO_BUILD_JOBS: '1'", arm)
        self.assertLess(arm.index('run: bash scripts/setup-build-swap.sh'),
                        arm.index('python3 scripts/install-source-codex.py --build-only'))

    def test_swap_setup_refuses_local_machine(self):
        result = subprocess.run(['bash', str(ROOT / 'scripts/setup-build-swap.sh')],
                                env={'PATH': os.environ['PATH']}, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('refusing to modify a non-hosted runner', result.stderr)


if __name__ == '__main__':
    unittest.main()
