#!/usr/bin/env python3
"""Offline integration checks for the feature workspace."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class Feature(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name)
        for directory in ['scripts', 'patches', 'tests', 'upstream/codex-rs']:
            (root / directory).mkdir(parents=True)
        for script in ['feature.py', 'install-source-codex.py', 'patch-coverage.py']:
            shutil.copy(ROOT / 'scripts' / script, root / 'scripts')
        workspace = root / 'upstream/codex-rs'
        (workspace / 'Cargo.toml').write_text(
            '[package]\nname="example"\nversion="1.0.0"\nedition="2021"\n[lib]\npath="lib.rs"\n')
        (workspace / 'Cargo.lock').write_text(
            'version = 4\n[[package]]\nname = "example"\nversion = "0.0.0"\n')
        (workspace / 'lib.rs').write_text('#[test] fn original() {}\n')
        self.archive = root / 'fixture.tgz'
        with tarfile.open(self.archive, 'w:gz') as tar:
            tar.add(root / 'upstream', arcname='upstream')
        release = {'source': {'sha256': hashlib.sha256(self.archive.read_bytes()).hexdigest()},
                   'profile': 'demo', 'patches': ['sample.patch', 'later.patch']}
        self.manifest = root / 'build.json'
        self.manifest.write_text(json.dumps({
            'schema_version': 1, 'default_version': '1.0.0', 'profiles': {'demo': {}},
            'release_repository': 'example', 'build': {}, 'releases': {'1.0.0': release, '0.1.0': release}}))
        (root / 'patches/sample.patch').write_text(
            '--- a/codex-rs/lib.rs\n+++ b/codex-rs/lib.rs\n@@ -1 +1 @@\n'
            '-#[test] fn original() {}\n+#[test] fn sample() {}\n')
        (root / 'patches/later.patch').write_text(
            '--- /dev/null\n+++ b/later\n@@ -0,0 +1 @@\n+later\n')
        self.coverage = root / 'tests/patch-coverage.json'
        self.coverage.write_text(json.dumps({'sample.patch': ['example::sample']}))

    def cli(self, *args, fail=False):
        result = subprocess.run([sys.executable, 'scripts/feature.py', *args],
                                cwd=self.root, capture_output=True, text=True,
                                env=dict(os.environ, CARGO_HOME=str(self.root / 'cargo'), CARGO_NET_OFFLINE='true'))
        self.assertEqual(result.returncode == 0, not fail, result.stderr)
        return result.stderr if fail else Path(result.stdout.strip())

    def test_edit(self):
        tree = self.cli('edit', 'sample', '--archive', self.archive)
        self.assertIn('keeping your changes', self.cli('edit', 'sample', fail=True))
        (tree / 'codex-rs/lib.rs').write_text('#[test] fn sample() { assert!(true); }\n')
        self.assertIn('stage all', self.cli('export', 'sample', fail=True))
        subprocess.run(['git', 'add', 'codex-rs/lib.rs'], cwd=tree, check=True)
        self.cli('export', 'sample')
        releases = json.loads(self.manifest.read_text())['releases']
        new, later = releases['1.0.0']['patches']
        self.assertEqual(later, 'later.patch')
        self.assertEqual(releases['0.1.0']['patches'][0], 'sample.patch')
        self.assertIn('assert!', (self.root / 'patches' / new).read_text())
        self.assertNotIn('assert!', (self.root / 'patches/sample.patch').read_text())
        self.assertIn('recipe changed', self.cli('export', 'sample', fail=True))

    def test_new(self):
        tree = self.cli('new', 'another', '--archive', self.archive)
        (tree / 'codex-rs/lib.rs').write_text('#[test] fn sample() {}\n#[test] fn another() {}\n')
        subprocess.run(['git', 'add', '.'], cwd=tree, check=True)
        self.cli('export', 'another', fail=True)
        self.cli('export', 'another', '--test', 'example::another')
        self.assertEqual(json.loads(self.coverage.read_text())['another.patch'], ['example::another'])
        self.assertEqual(len(json.loads(self.manifest.read_text())['releases']['1.0.0']['patches']), 3)

    def test_invalid(self):
        self.cli('new', '../outside', fail=True)
        self.archive.write_text('changed')
        self.assertIn('checksum mismatch', self.cli('new', 'another', '--archive', self.archive, fail=True))

    @unittest.skipUnless(shutil.which('cargo-nextest'), 'requires cargo-nextest')
    def test_selection(self):
        self.cli('edit', 'sample', '--archive', self.archive)
        self.cli('test', 'sample')
        self.assertIn('required test absent', self.cli('test', 'sample', '--test', 'example::missing', fail=True))


if __name__ == '__main__':
    unittest.main()
