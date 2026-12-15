"""Check a reviewed PR against its actual pull_request run, or audit a release."""
import argparse
import json
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys

REPO = 'xunzhou/codex-nix'
ROOT = Path(__file__).resolve().parent.parent
GH = shutil.which('gh-personal') or 'gh'


def api(path, *args):
    return json.loads(subprocess.check_output(
        [GH, 'api', f'repos/{REPO}/{path}', *args], timeout=45))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def successful_jobs(run, expected):
    print(f"Run https://github.com/{REPO}/actions/runs/{run['id']} ({run['status']})")
    jobs = api(f"actions/runs/{run['id']}/jobs?per_page=100")
    require(len(jobs['jobs']) == jobs['total_count'], 'Incomplete job listing')
    for name in expected:
        results = [j['conclusion'] or j['status'] for j in jobs['jobs'] if j['name'] == name]
        require(results == ['success'], f'{name} needs attention: {results}')
    require(run['status'] == 'completed' and run['conclusion'] == 'success', 'Run not green')


def pr_gate(number, reviewed=None):
    pr = api(f'pulls/{number}')
    head = pr['head']['sha']
    base = pr['base']['sha']
    print(f'PR #{number} head {head} base {base}')
    require(pr['state'] == 'open' and not pr['draft'] and pr['base']['ref'] == 'main',
            'Expected an open, ready PR to main')
    require(pr['head']['repo']['full_name'] == REPO, 'External contribution requires owner review')
    require(not reviewed or reviewed == head, 'Reviewed head changed')
    runs = api(f'actions/workflows/check.yml/runs?event=pull_request&head_sha={head}&per_page=100')
    run = next((r for r in runs['workflow_runs'] if r['event'] == 'pull_request'
                and r['head_sha'] == head and r['path'] == '.github/workflows/check.yml'
                and any(p['number'] == number and p['base']['sha'] == base
                        and p['head']['sha'] == head for p in r['pull_requests'])), None)
    require(run, 'No Check run for this PR head and base. Refresh the branch and run CI.')
    successful_jobs(run, ['check', 'PR tests', 'PR release'])
    fresh = api(f'pulls/{number}')
    require(fresh['head']['sha'] == head and fresh['base']['sha'] == base and
            fresh['state'] == 'open' and not fresh['draft'] and fresh['mergeable'] is True and
            fresh['mergeable_state'] == 'clean', 'PR changed or merge blocked')
    if reviewed is not None:
        result = api(f'pulls/{number}/merge', '--method', 'PUT', '-f', f'sha={head}',
                     '-f', 'merge_method=merge')
        require(result['merged'] is True, 'Merge not confirmed. Re-read PR before retrying.')
        print('Merged', result['sha'])
    else:
        print('Checks passed. Review scope and diff before merging.')


def audit_release(run_id):
    run = api(f'actions/runs/{run_id}')
    require(run['path'] == '.github/workflows/update.yml' and run['head_branch'] == 'main',
            'Expected an Update Codex run on main')
    successful_jobs(run, ['Publish combined release', 'Verify fresh release import / install-smoke',
                          'Verify public native download on ubuntu-24.04',
                          'Verify public native download on ubuntu-24.04-arm'])
    latest = api('releases/latest')
    probe = runpy.run_path(str(ROOT / 'scripts/probe-update.py'))
    checkout = Path.cwd()
    version = json.loads((checkout / 'build.json').read_text())['default_version']
    sha = probe['command']('git', 'rev-parse', 'HEAD').strip()
    require(sha == api('branches/main')['commit']['sha'], 'Audit from a fresh checkout of main')
    require(not probe['command']('git', 'status', '--porcelain'), 'Audit from a clean checkout')
    require(probe['complete_release'](latest, version, sha, checkout=checkout), 'Latest does not cover current main')
    require(latest['target_commitish'] in (run['head_sha'], sha) and
            run['created_at'] <= latest['published_at'] <= run['updated_at'],
            'Cannot bind this run to Latest. Inspect the publication job and tag.')
    print('Verified', latest['tag_name'], latest['target_commitish'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    pr = commands.add_parser('pr')
    pr.add_argument('number', type=int)
    pr.add_argument('--merge-reviewed', metavar='FULL_HEAD_SHA')
    release = commands.add_parser('release')
    release.add_argument('run_id', type=int)
    args = parser.parse_args()
    if hasattr(args, 'run_id'):
        audit_release(args.run_id)
    else:
        if args.merge_reviewed is not None:
            require(re.fullmatch(r'[0-9a-f]{40}', args.merge_reviewed), 'Full SHA required')
        pr_gate(args.number, args.merge_reviewed)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, TypeError, subprocess.SubprocessError, OSError) as exc:
        sys.exit(f'Maintainer check stopped: {exc}')
