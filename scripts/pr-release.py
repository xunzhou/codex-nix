#!/usr/bin/env python3
"""Identify patch-level PRs eligible for a single release build on main.

Compare the GitHub merge tree to the event's base, never just a branch name
or a PR label. No PR binary or cache is promoted into the publisher.
"""
import json
import re
import subprocess
import sys


def git(*args):
    return subprocess.check_output(['git', *args])


def can_defer(base, head='HEAD'):
    diff = git('diff', '--no-renames', '--raw', '-z', base, head, '--').split(b'\0')
    if diff[1::2] not in ([b'build.json'], [b'build.json', b'package.nix']):
        return False
    if any(not row.startswith(b':100644 100644 ') for row in diff[:-1:2]):
        return False

    expected = json.loads(git('show', f'{base}:build.json'))
    manifest = git('show', f'{head}:build.json')
    candidate = json.loads(manifest)
    old, new = expected['default_version'], candidate['default_version']
    series, patch = old.rsplit('.', 1)
    if not re.fullmatch(re.escape(series) + r'\.[1-9][0-9]*', new):
        return False
    if int(new.split('.')[-1]) <= int(patch) or new in expected['releases']:
        return False

    source = candidate['releases'][new]['source']
    if (set(source) != {'url', 'sha256', 'nar_hash'}
            or source['url'] != f'https://github.com/openai/codex/archive/refs/tags/rust-v{new}.tar.gz'
            or not re.fullmatch('[a-f0-9]{64}', source['sha256'])
            or not re.fullmatch('sha256-[A-Za-z0-9+/]{43}=', source['nar_hash'])):
        return False
    # Keep the profile, dependency pin, ordered patch list and previous recipes
    # byte-for-byte canonical. Also allow the updater's single-recipe format.
    expected['default_version'] = new
    recipe = dict(expected['releases'][old], source=source)
    expected['releases'][new] = recipe
    if list(candidate['releases']) == [new]:
        expected['releases'] = {new: recipe}
    if manifest != (json.dumps(expected, indent=2) + '\n').encode():
        return False

    package = git('show', f'{base}:package.nix')
    # The current Rust compatibility patch is enabled by exact version.
    suffix = b' ]) ./patches/rust-1.95-0.174.0.patch;'
    package = package.replace(f'"{old}"'.encode() + suffix, f'"{old}" "{new}"'.encode() + suffix)
    return git('show', f'{head}:package.nix') == package


if __name__ == '__main__':
    print('defer=true' if can_defer(sys.argv[1]) else 'defer=false')
