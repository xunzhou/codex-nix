#!/usr/bin/env python3
"""Edit one patch against the complete, pinned Codex workspace."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = ROOT / '.scratch/features'
MANIFEST = ROOT / 'build.json'
COVERAGE = ROOT / 'tests/patch-coverage.json'


def git(tree, *args, data=None, index=None):
    # A caller's GIT_DIR or GIT_INDEX_FILE must never redirect scratch edits.
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
    if index:
        env['GIT_INDEX_FILE'] = str(index)
    return subprocess.check_output(
        ['git', '-c', 'user.name=Feature developer', '-c', 'user.email=local@localhost',
         *args], cwd=tree, input=data, env=env)


def prepare(work, release, patches, archive, version):
    if work.exists():
        raise ValueError(f'checkout exists, keeping your changes in {work}')
    SCRATCH.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=SCRATCH) as temp:
        temp = Path(temp)
        source = release['source']
        if archive is None:
            archive = SCRATCH / (source['sha256'] + '.tar.gz')
            if not archive.exists():
                subprocess.run(['curl', '-fL', '--retry', '3', '-o', temp / 'download',
                                source['url']], check=True)
                archive_tmp = temp / 'download'
            else:
                archive_tmp = archive
        else:
            archive_tmp = archive
        with archive_tmp.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != source['sha256']:
                raise ValueError('source checksum mismatch')
            if archive_tmp != archive:
                archive_tmp.replace(archive)
            stream.seek(0)
            with tarfile.open(fileobj=stream) as tar:
                tar.extractall(temp / 'source', filter='data')
        tree, = (temp / 'source').iterdir()
        if not tree.is_dir() or tree.is_symlink() or (tree / '.git').exists():
            raise ValueError('invalid source root')
        installer = runpy.run_path(str(ROOT / 'scripts/install-source-codex.py'))
        installer['normalize_lock'](tree, version)
        git(tree, 'init', '-q')
        git(tree, 'add', '-f', '.')
        git(tree, 'commit', '-qm', 'Pinned upstream')
        for patch in patches:
            git(tree, 'apply', '--index', patch)
            git(tree, 'commit', '-qm', patch.name)
        work.mkdir()
        tree.rename(work / 'tree')


def run_tests(tree, tests, version):
    installer = runpy.run_path(str(ROOT / 'scripts/install-source-codex.py'))
    env = dict(os.environ, CARGO_TARGET_DIR=str(SCRATCH / 'target'))
    installer['prepare_build_assets'](installer['load_recipe'](MANIFEST, version), SCRATCH, env)
    packages = sorted({test.split('::')[0] for test in tests})
    selector = ' | '.join(f'(package(={package}) & test(/(^|::){name}$/))'
                          for package, name in (test.split('::') for test in tests))
    flags = ['--locked', '--lib', *[a for p in packages for a in ('-p', p)], '-E', selector]
    cwd = tree / 'codex-rs'
    inventory = json.loads(subprocess.check_output(
        ['cargo', 'nextest', 'list', '--message-format=json', *flags], cwd=cwd, env=env))
    check = runpy.run_path(str(ROOT / 'scripts/patch-coverage.py'))['check']
    check({'feature.patch': tests}, ['feature.patch'], inventory)
    subprocess.run(['cargo', 'nextest', 'run', *flags], cwd=cwd, env=env, check=True)


def export(tree, patches, position):
    if git(tree, 'diff', '--name-only') or git(tree, 'ls-files', '--others', '--exclude-standard'):
        raise ValueError('stage all intended changes in the feature checkout first')
    if git(tree, 'diff', '--cached', '--name-only', '--', 'codex-rs/Cargo.lock'):
        raise ValueError('lockfile changes require manual dependency review')
    staged = git(tree, 'diff', '--cached', '--binary', '--full-index')
    if not staged:
        raise ValueError('no staged changes')
    # Fold the staged diff into its original slot. Prove the stack produces
    # exactly the working index, even when later features touch the same files.
    before = f'HEAD~{len(patches) - position}'
    with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
        index = Path(directory) / 'index'
        git(tree, 'read-tree', before, index=index)
        if position < len(patches):
            git(tree, 'apply', '--cached', patches[position], index=index)
        git(tree, 'apply', '--cached', '-', data=staged, index=index)
        result = git(tree, 'diff', '--binary', '--full-index', '--cached', before, index=index)
        if not result:
            raise ValueError('empty patch, review retirement manually')
        git(tree, 'read-tree', before, index=index)
        git(tree, 'apply', '--cached', '-', data=result, index=index)
        for patch in patches[position + 1:]:
            git(tree, 'apply', '--cached', patch, index=index)
        if git(tree, 'write-tree', index=index) != git(tree, 'write-tree'):
            raise ValueError('later patches changed the exported result')
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('new', 'edit', 'test', 'export'))
    parser.add_argument('name')
    parser.add_argument('--archive', type=Path, help='local pinned source archive for new/edit')
    parser.add_argument('--test', action='append', help='package::test_name for test/export')
    args = parser.parse_args()
    if not re.fullmatch('[a-z][a-z0-9-]*', args.name):
        parser.error('expected a lowercase feature slug')
    if ((args.archive and args.action not in ('new', 'edit'))
            or (args.test and args.action in ('new', 'edit'))):
        parser.error('option does not apply to this action')
    manifest = json.loads(MANIFEST.read_text())
    version = manifest['default_version']
    release = manifest['releases'][version]
    paths = release['patches']
    patches = [ROOT / 'patches' / name for name in paths]
    names = [patch.name for patch in patches]
    name = args.name + '.patch'
    work = SCRATCH / args.name
    tree = work / 'tree'
    identity = hashlib.sha256(MANIFEST.read_bytes())
    for path in [COVERAGE, *patches]:
        identity.update(hashlib.sha256(path.read_bytes()).digest())
    if args.action in ('new', 'edit'):
        if (name in names) != (args.action == 'edit'):
            parser.error('use edit for a current patch or new for a new feature')
        prepare(work, release, patches, args.archive, version)
        (work / 'state').write_text(identity.hexdigest() + git(tree, 'rev-parse', 'HEAD').decode())
        print(tree)
        return
    if not (tree / '.git').is_dir() or (work / 'state').read_text() != (
            identity.hexdigest() + git(tree, 'rev-parse', 'HEAD').decode()):
        raise ValueError('checkout or recipe changed, prepare a fresh checkout')
    coverage = json.loads(COVERAGE.read_text())
    tests = list(dict.fromkeys(coverage.get(name, []) + (args.test or [])))
    if name == 'build-identity.patch':
        parser.error('build-identity requires the installed binary smoke check')
    if not tests or any(not re.fullmatch(r'[a-zA-Z0-9_-]+::[a-zA-Z0-9_]+', t) for t in tests):
        parser.error('provide --test package::test_name for each required library test')
    if args.action == 'test':
        run_tests(tree, tests, version)
        return
    position = names.index(name) if name in names else len(names)
    patch = export(tree, patches, position)
    relative = f'{version}/{hashlib.sha256(patch).hexdigest()[:16]}/{name}'
    destination = ROOT / 'patches' / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open('xb') as stream:
        stream.write(patch)
    paths[position:position + 1] = [relative]
    coverage[name] = tests
    MANIFEST.write_text(json.dumps(manifest, indent=2) + '\n')
    COVERAGE.write_text(json.dumps(coverage, indent=2) + '\n')
    print(f'Exported {destination}. Review PATCHES.md, package.nix and tests/nextest-flags.py.')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f'feature: {exc}')
