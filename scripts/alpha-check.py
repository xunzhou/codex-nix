#!/usr/bin/env python3
"""Replay the default recipe on an upstream alpha without checking out or building it."""
import argparse
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = 'https://github.com/openai/codex.git'
NUMBER = r'(?:0|[1-9][0-9]*)'
ALPHA = re.compile(rf'{NUMBER}\.{NUMBER}\.{NUMBER}-alpha\.{NUMBER}')


def git(repo, *args, check=True):
    # Keep upstream data out of the filesystem checkout and ignore ambient
    # Git settings such as URL rewrites, filters and alternate index paths.
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0')
    return subprocess.run(['git', *args], cwd=repo, env=env, capture_output=True,
                          check=check, timeout=180)


def inspect_alpha(version, root=ROOT):
    if not ALPHA.fullmatch(version) or len(version) > 64:
        raise ValueError('expected a numeric alpha version')
    manifest = root / 'build.json'
    stable = json.loads(manifest.read_text())['default_version']
    loader = runpy.run_path(str(ROOT / 'scripts/install-source-codex.py'))['load_recipe']
    recipe = loader(manifest, stable)
    with tempfile.TemporaryDirectory(prefix='codex-alpha-') as directory:
        git(directory, 'init', '-q', '--bare', '--template=')
        git(directory, 'fetch', '--no-tags', '--depth=1', UPSTREAM, 'refs/tags/rust-v' + version)
        commit = git(directory, 'rev-parse', 'FETCH_HEAD^{commit}').stdout.decode().strip()
        git(directory, 'read-tree', commit)

        def cargo(name):
            return tomllib.loads(git(directory, 'cat-file', 'blob', ':codex-rs/' + name).stdout.decode())

        if cargo('Cargo.toml')['workspace']['package']['version'] != version:
            raise ValueError('upstream version mismatch')
        packages = cargo('Cargo.lock')['package']
        changed = [name for name, expected in recipe.get('crate_versions', {}).items()
                   if {p['version'] for p in packages if p['name'] == name} != {expected}]
        failed = []
        patches = (root / 'patches').resolve()
        for name in recipe['patches']:
            path = (patches / name).resolve(strict=True)
            if not path.is_relative_to(patches) or not path.is_file():
                raise ValueError('invalid reviewed patch')
            # Each application is atomic. Later failures may depend on an
            # earlier missing patch, so keep them in recipe order.
            result = git(directory, 'apply', '--cached', str(path), check=False)
            if result.returncode == 1:
                failed.append(name)
            else:
                result.check_returncode()
        return dict(version=version, commit=commit, recipe=stable, patch_count=len(recipe['patches']),
                    changed_crates=changed, failed_patches=failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('version', help='upstream alpha version without rust-v')
    args = parser.parse_args()
    try:
        report = inspect_alpha(args.version)
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError):
        print('Alpha check incomplete. Check version, source fetch and recipe.', file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return int(bool(report['changed_crates'] or report['failed_patches']))


if __name__ == '__main__':
    sys.exit(main())
