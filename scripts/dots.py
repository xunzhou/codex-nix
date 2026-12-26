"""Validate a release notification against GitHub. Dry-run unless --dispatch."""
import argparse
import base64
import json
import re
import shutil
import subprocess
import sys

from release_listing import listing

REPO = 'xunzhou/codex-nix'
GH = shutil.which('gh-personal') or 'gh'
VERSION = r'(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)'
TAG = re.compile(r'rust-v(' + VERSION + r')(?:-alpha\.([1-9][0-9]*))?')


def api(path):
    return json.loads(subprocess.check_output(
        [GH, 'api', '--method', 'GET', 'repos/' + REPO + '/' + path], timeout=30))


def numeric(version):
    return tuple(map(int, version.split('.')))


def plan(tag):
    match = TAG.fullmatch(tag)
    if not match or (match[2] and int(match[2]) % 5):
        return None
    alpha = bool(match[2])
    candidates = []
    for row in listing(GH):
        found = TAG.fullmatch(row['tag_name'])
        if (found and not row['draft'] and row['prerelease'] == alpha
                and bool(found[2]) == alpha):
            candidates.append((numeric(found[1]), int(found[2] or 0), row['tag_name']))
    if not candidates or max(candidates)[2] != tag:
        return None
    # An event may have been delayed. Never explicitly dispatch an old stable.
    content = api('contents/build.json?ref=main')
    pin = json.loads(base64.b64decode(content['content']))['default_version']
    if not re.fullmatch(VERSION, pin):
        raise ValueError('invalid pin')
    if numeric(match[1]) <= numeric(pin):
        return None
    workflow = 'alpha-check.yml' if alpha else 'update.yml'
    version = tag.removeprefix('rust-v')
    title = 'Alpha compatibility ' + version if alpha else 'Update Codex (dots-' + version + ')'
    for name in (['update.yml', workflow] if alpha else [workflow]):
        runs = api(f'actions/workflows/{name}/runs?branch=main&per_page=100')
        if len(runs['workflow_runs']) != min(100, runs['total_count']):
            raise ValueError('incomplete workflow history')
        for run in runs['workflow_runs']:
            if run['status'] != 'completed' or run['display_title'] == title:
                return None
    # Stable dispatch selects the highest stable again under the workflow lock.
    # No retry override. The probe owns claims, cooldown and publication checks.
    inputs = {'version': version} if alpha else {'request_id': 'dots-' + version}
    return workflow, inputs


def notify(tag, dispatch=False):
    action = plan(tag)
    if not action:
        return 'No dispatch'
    workflow, inputs = action
    if dispatch:
        subprocess.run([GH, 'api', '--method', 'POST',
                        f'repos/{REPO}/actions/workflows/{workflow}/dispatches', '--input', '-'],
                       input=json.dumps(dict(ref='main', inputs=inputs)), text=True,
                       check=True, timeout=30)
    return ('Submitted ' if dispatch else 'Would submit ') + workflow + ' for ' + tag


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('tag')
    parser.add_argument('--dispatch', action='store_true')
    args = parser.parse_args()
    try:
        print(notify(args.tag, args.dispatch))
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        sys.exit('Check GitHub history before retrying. Dispatch status unconfirmed.')
