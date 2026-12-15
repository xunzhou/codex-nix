#!/usr/bin/env python3
"""Check that the release filter selects each required compiled Rust test."""
import json
from pathlib import Path
import sys


def check(required, patches, inventory):
    # The CLI smoke assertion runs the installed executable in package.nix.
    names = [Path(p).name for p in patches if Path(p).name != 'build-identity.patch']
    if sorted(names) != sorted(required):
        raise ValueError(f'patch coverage inventory differs from recipe: {sorted(set(names) ^ set(required))}')
    selected = {
        suite['package-name'] + '::' + name.split('::')[-1]
        for suite in inventory['rust-suites'].values()
        if suite['status'] == 'listed' and suite['kind'] == 'lib'
        for name, case in suite['testcases'].items()
        if case['kind'] == 'test' and not case['ignored'] and case['filter-match']['status'] == 'matches'
    }
    for patch, tests in required.items():
        missing = sorted(set(tests) - selected)
        if not tests or missing:
            raise ValueError(f'{patch}: required test absent, ignored or filtered out: {missing}')
        print(f'{patch}: {len(tests)} required tests selected')


if __name__ == '__main__':
    check(json.loads(Path(sys.argv[1]).read_text()), sys.argv[2:], json.load(sys.stdin))
