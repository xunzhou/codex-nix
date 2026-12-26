"""Offline compatibility checks against a synthetic upstream tag."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
check = runpy.run_path(str(ROOT / 'scripts/alpha-check.py'))
VERSION = '1.2.3-alpha.10'


class AlphaCheck(unittest.TestCase):
    def test_untrusted_inputs_rejected_before_fetch(self):
        with patch.object(subprocess, 'run') as run:
            for value in ('1.2.3', 'rust-v' + VERSION, VERSION + '\n', VERSION + '/other',
                          '1.2.3-alpha.01', '--help', '1.2.3-alpha.1; exit 0'):
                with self.assertRaises(ValueError):
                    check['inspect_alpha'](value)
            run.assert_not_called()

    def test_exit_status(self):
        with patch.object(sys, 'argv', ['alpha-check.py', VERSION]), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            for result, expected in ((dict(changed_crates=[], failed_patches=[]), 0),
                                     (dict(changed_crates=['v8'], failed_patches=[]), 1),
                                     (dict(changed_crates=[], failed_patches=['a']), 1)):
                with patch.dict(check['main'].__globals__, inspect_alpha=lambda _: result):
                    self.assertEqual(check['main'](), expected)
            with patch.object(subprocess, 'run', side_effect=OSError):
                self.assertEqual(check['main'](), 2)

    def test_ordered_replay_and_crate_drift(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            upstream = root / 'upstream'
            cargo = upstream / 'codex-rs'
            cargo.mkdir(parents=True)
            (cargo / 'Cargo.toml').write_text(f'[workspace.package]\nversion="{VERSION}"\n')
            (cargo / 'Cargo.lock').write_text('[[package]]\nname="v8"\nversion="1"\n')
            (upstream / 'file').write_text('before\n')
            git = check['git']
            git(upstream, 'init', '-q', '--template=')
            git(upstream, 'add', '.')
            git(upstream, '-c', 'user.name=test', '-c', 'user.email=test@example.org',
                'commit', '-qm', 'alpha')
            git(upstream, 'tag', 'rust-v' + VERSION)
            git(upstream, 'tag', 'rust-v1.2.3-alpha.11')
            patches = root / 'patches'
            patches.mkdir()
            for name, old, new in [('first', 'before', 'middle'), ('second', 'middle', 'after')]:
                (patches / name).write_text(f'--- a/file\n+++ b/file\n@@ -1 +1 @@\n-{old}\n+{new}\n')
            pins = dict(v8='1')
            stack = ['first', 'second']
            recipe = dict(schema_version=1, default_version='1.2.2', release_repository='example/test',
                          build={}, profiles=dict(native=dict(crate_versions=pins)),
                          releases={'1.2.2': dict(profile='native', patches=stack)})
            manifest = root / 'build.json'
            manifest.write_text(json.dumps(recipe))
            with patch.dict(check['inspect_alpha'].__globals__, UPSTREAM=str(upstream)):
                clean = check['inspect_alpha'](VERSION, root)
                self.assertEqual(clean['failed_patches'], [])
                self.assertEqual(clean['changed_crates'], [])
                stack.reverse()
                pins['v8'] = '2'
                manifest.write_text(json.dumps(recipe))
                drift = check['inspect_alpha'](VERSION, root)
                self.assertEqual(drift['failed_patches'], ['second'])
                self.assertEqual(drift['changed_crates'], ['v8'])
                self.assertEqual(manifest.read_text(), json.dumps(recipe))
                self.assertEqual((upstream / 'file').read_text(), 'before\n')
                with self.assertRaisesRegex(ValueError, 'version mismatch'):
                    check['inspect_alpha']('1.2.3-alpha.11', root)


if __name__ == '__main__':
    unittest.main()
