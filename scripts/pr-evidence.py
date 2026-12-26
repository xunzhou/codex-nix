"""Reuse only real compiled PR checks from a trusted merge with unchanged inputs."""
import json
import re
import subprocess
import sys

REPO = 'xunzhou/codex-nix'
WORKFLOW = '.github/workflows/check.yml'
# Exact paths only. Everything else (including this script and the workflow)
# needs the full build. The check job always exercises the changed tooling.
TOOLS = {
    'README.md', 'AGENTS.md', 'PATCHES.md', 'FEATURES.md', 'DOTS.md', 'ALPHA.md', 'justfile',
    'scripts/maintain.py', 'tests/maintain.py',
    'scripts/release_listing.py', 'scripts/probe-update.py', 'tests/update-probe.py',
    'scripts/route-release.py', 'tests/route-release.py',
    'scripts/feature.py', 'tests/feature.py',
    'scripts/alpha-check.py', 'tests/alpha-check.py',
    'scripts/dots.py', 'tests/dots.py',
}
COMPILED = {'PR release': 'Build and smoke-test release binaries',
            'PR tests': 'Run patched workspace tests'}


def git(*args):
    return subprocess.check_output(['git', *args], timeout=10).decode()


def api(path):
    # Public GETs only, no Actions permissions, redirects or user configuration.
    return json.loads(subprocess.check_output(
        ['curl', '--disable', '-fsS', '--proto', '=https', '--max-time', '5',
         f'https://api.github.com/repos/{REPO}/{path}'], timeout=7))


def tooling_only(base, head):
    changes = git('diff', '--raw', '--no-ext-diff', '--ignore-submodules=none',
                  '--no-renames', '-z', base, head, '--').split('\0')
    for record, path in zip(changes[::2], changes[1::2]):
        if path not in TOOLS or not re.fullmatch(
                r':(100644|100755) \1 [a-f0-9]+ [a-f0-9]+ M', record):
            return False
    return len(changes) > 1


def green(item):
    return item['status'] == 'completed' and item['conclusion'] == 'success'


def compiled(run, tip):
    result = api(f"actions/runs/{run['id']}/attempts/1/jobs?per_page=100")
    jobs = result['jobs']
    if (result['total_count'] != len(jobs) or len(jobs) != 3
            or {j['name'] for j in jobs} != {'check', *COMPILED}):
        return False
    for job in jobs:
        if not green(job) or job['head_sha'] != tip or job['run_id'] != run['id']:
            return False
        required = COMPILED.get(job['name'])
        if required and [green(s) for s in job['steps'] if s['name'] == required] != [True]:
            return False
    return True


def evidence(merge, parent, tip, number):
    # The synthetic PR merge has exactly the tip's tree if the tip includes
    # its base. Confirm that tree became main, including the workflow itself.
    if git('merge-base', parent, tip).strip() != parent or git(
            'rev-parse', tip + '^{tree}') != git('rev-parse', merge + '^{tree}'):
        return None
    pr = api(f'pulls/{number}')
    if not (pr['merged'] is True and pr['merge_commit_sha'] == merge
            and pr['base']['ref'] == 'main' and pr['base']['sha'] == parent
            and pr['head']['repo']['full_name'] == REPO and pr['head']['sha'] == tip):
        return None
    # GitHub may clear run.pull_requests when the PR branch is deleted.
    # The trusted workflow embeds the event number and exact base in run-name.
    runs = api(f'actions/workflows/check.yml/runs?event=pull_request&head_sha={tip}&per_page=10')
    for run in runs['workflow_runs']:
        if (run['event'] == 'pull_request' and run['path'] == WORKFLOW
                and run['head_repository']['full_name'] == REPO and run['head_sha'] == tip
                and run['head_branch'] == pr['head']['ref']
                and run['display_title'] == f'Check PR #{number} on main@{parent}'):
            if (green(run) and run['run_attempt'] == 1 and type(run['id']) is int
                    and run['id'] > 0 and run['updated_at'] <= pr['merged_at']
                    and compiled(run, tip)):
                return run['id']
            break
    return None


def find(base):
    if not re.fullmatch('[a-f0-9]{40}', base) or not tooling_only(base, 'HEAD'):
        return None
    # Bounded history lets several adjacent tooling PRs share one full build.
    for row in git('log', '--first-parent', '-4', '--format=%H %P %s', base).splitlines():
        match = re.fullmatch(r'([a-f0-9]{40}) ([a-f0-9]{40}) ([a-f0-9]{40}) Merge pull request #([0-9]+) from .+', row)
        if not match:
            break
        merge, parent, tip, number = match.groups()
        result = evidence(merge, parent, tip, number)
        if result:
            return result
        if not tooling_only(parent, merge):
            break
    return None


if __name__ == '__main__':
    try:
        run_id = find(sys.argv[1])
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
        run_id = None
    print('evidence=' + (str(run_id) if run_id else ''))
