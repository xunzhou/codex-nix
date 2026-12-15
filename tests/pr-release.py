#!/usr/bin/env python3
"""Exercise release routing against committed base and candidate Git trees."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PLAN = ROOT / 'scripts/pr-release.py'


class PrReleaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.git('init', '-q')
        self.package = self.repo / 'package.nix'
        self.manifest = self.repo / 'build.json'
        self.old = '0.177.3'
        self.new = '0.177.4'
        self.data = {'default_version': self.old, 'releases': {self.old: {
            'profile': 'v8', 'patches': ['one.patch'], 'cargo_hash': 'same'}}}
        self.package.write_text('builtins.elem version [ "0.177.3" ]) ./patches/rust-1.95-0.174.0.patch;')
        self.base = self.commit()
        self.update(self.new)

    def git(self, *args):
        return subprocess.check_output(['git', '-c', 'user.name=test', '-c', 'user.email=test@example.com',
                                        *args], cwd=self.repo, text=True).strip()

    def commit(self):
        self.manifest.write_text(json.dumps(self.data, indent=2) + '\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')
        return self.git('rev-parse', 'HEAD')

    def update(self, version):
        self.data['default_version'] = version
        self.data['releases'][version] = dict(self.data['releases'][self.old], source={
            'url': f'https://github.com/openai/codex/archive/refs/tags/rust-v{version}.tar.gz',
            'sha256': 'a' * 64, 'nar_hash': 'sha256-' + 'A' * 43 + '='})
        self.package.write_text(self.package.read_text().replace(' ])', f' "{version}" ])'))

    def assert_plan(self, expected):
        self.commit()
        output = subprocess.check_output(['python3', PLAN, self.base], cwd=self.repo, text=True)
        self.assertEqual(output, f'defer={expected}\n')

    def test_patch_release_with_compatibility_append(self):
        self.assert_plan('true')

    def test_single_recipe(self):
        del self.data['releases'][self.old]
        self.assert_plan('true')

    def test_recipe_without_compatibility_patch(self):
        self.package.write_text('no compatibility patch')
        self.base = self.commit()
        self.update('0.177.5')
        self.assert_plan('true')

    def test_unrelated_file(self):
        (self.repo / 'other.patch').touch()
        self.assert_plan('false')

    def test_package_change(self):
        self.package.write_text('other Nix code')
        self.assert_plan('false')

    def test_missing_compatibility_append(self):
        self.git('restore', 'package.nix')
        self.assert_plan('false')

    def test_profile_or_build_input_changes(self):
        for key, value in [('profile', 'different'), ('patches', []), ('cargo_hash', 'new')]:
            with self.subTest(key=key):
                self.data['releases'][self.new][key] = value
                self.assert_plan('false')
                self.data['releases'][self.new][key] = self.data['releases'][self.old][key]

    def test_unexpected_source(self):
        self.data['releases'][self.new]['source']['url'] = 'https://example.org'
        self.assert_plan('false')

    def test_wrong_release_series_or_rollback(self):
        for version in ['0.178.1', '0.177.2']:
            with self.subTest(version=version):
                self.git('restore', '--source', self.base, 'package.nix')
                self.data = json.loads(self.git('show', self.base + ':build.json'))
                self.update(version)
                self.assert_plan('false')


class WorkflowTests(unittest.TestCase):
    def test_only_release_build_can_be_deferred(self):
        workflow = (ROOT / '.github/workflows/check.yml').read_text()
        release, tests = workflow.split('  pr-release:\n', 1)[1].split('  pr-tests:\n')
        self.assertIn("github.base_ref == 'main'", release)
        self.assertIn('github.event.pull_request.head.repo.full_name == github.repository', release)
        self.assertIn('github.event.pull_request.base.sha', release)
        self.assertIn('python3 scripts/pr-release.py "$BASE_SHA"', release)
        self.assertIn('sha256sum -c -', release)
        for name in ['Cache release dependencies', 'Build and smoke-test release binaries']:
            self.assertIn(f"name: {name}\n        if: steps.plan.outputs.defer != 'true'", release)
        self.assertNotIn('defer', tests)
        self.assertIn('build -L .#codex.prTests', tests)


if __name__ == '__main__':
    unittest.main()
