"""Require a real prior compiled run and identical inputs for tooling PRs."""
from pathlib import Path
import os
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
probe = runpy.run_path(str(ROOT / 'scripts/pr-evidence.py'))
find = probe['find']
repo = probe['REPO']


class Evidence(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(
            ['git', '-c', 'user.email=test@example.org', '-c', 'user.name=test', *args],
            text=True).strip()

    def commit(self, path, data='changed'):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
        self.git('add', '.')
        self.git('commit', '-qm', 'change')
        return self.git('rev-parse', 'HEAD')

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(tmp.name)
        self.git('init', '-q', '-b', 'main')
        parent = self.commit('scripts/probe-update.py', 'old')
        self.git('checkout', '-qb', 'feature')
        tip = self.commit('package.nix')
        self.git('checkout', '-q', 'main')
        self.git('merge', '--no-ff', '-qm', 'Merge pull request #8 from xunzhou/feature', tip)
        self.base = self.git('rev-parse', 'HEAD')
        self.commit('scripts/probe-update.py')
        self.pr = dict(merged=True, merge_commit_sha=self.base, merged_at='2026-01-02T10:00:00Z',
                       base=dict(ref='main', sha=parent),
                       head=dict(repo=dict(full_name=repo), sha=tip, ref='feature'))
        green = dict(status='completed', conclusion='success')
        self.run = dict(**green, id=17, event='pull_request', head_repository=dict(full_name=repo),
                        path='.github/workflows/check.yml', head_sha=tip, head_branch='feature',
                        display_title=f'Check PR #8 on main@{parent}', run_attempt=1,
                        updated_at='2026-01-02T09:00:00Z')
        self.jobs = [dict(**green, name=name, head_sha=tip, run_id=17,
                          steps=[dict(**green, name=step)]) for name, step in [
                              ('check', 'Run shell suites'), ('PR tests', 'Run patched workspace tests'),
                              ('PR release', 'Build and smoke-test release binaries')]]
        self.requests = {
            'pulls/8': self.pr,
            f'actions/workflows/check.yml/runs?event=pull_request&head_sha={tip}&per_page=10':
                {'workflow_runs': [self.run]},
            'actions/runs/17/attempts/1/jobs?per_page=100': dict(total_count=3, jobs=self.jobs)}
        mock = patch.dict(find.__globals__, api=self.requests.__getitem__)
        mock.start()
        self.addCleanup(mock.stop)

    def test_only_exact_prior_evidence(self):
        self.assertEqual(find(self.base), 17)
        for record, key, value in [
                (self.pr, 'merged', False), (self.pr, 'merge_commit_sha', 'wrong'),
                (self.pr['head']['repo'], 'full_name', 'other/repo'),
                (self.run, 'event', 'push'), (self.run, 'run_attempt', 2),
                (self.run, 'updated_at', '2026-01-03T00:00:00Z'),
                (self.run, 'display_title', 'uncertain'), (self.run, 'head_sha', 'wrong'),
                (self.run['head_repository'], 'full_name', 'fork'),
                (self.jobs[0], 'conclusion', 'failure'),
                (self.jobs[1]['steps'][0], 'conclusion', 'skipped'),
                (self.jobs[2]['steps'][0], 'conclusion', 'skipped'),
                (self.jobs[1], 'head_sha', 'other'), (self.jobs[2], 'steps', [])]:
            with self.subTest(key=key), patch.dict(record, {key: value}):
                self.assertIsNone(find(self.base))

    def test_unknown_or_structural_changes_always_build(self):
        for name in ['package.nix', '.github/workflows/check.yml', 'tests/patch-coverage.json',
                     'scripts/pr-evidence.py', 'new-file', 'README.md']:
            with self.subTest(name=name):
                self.commit(name, 'new')
                self.assertIsNone(find(self.base))
                self.git('revert', '--no-edit', 'HEAD')
        self.git('update-index', '--chmod=+x', 'scripts/probe-update.py')
        self.git('commit', '-qm', 'mode change')
        self.assertIsNone(find(self.base))

    def test_workflow_runs_base_script_and_keeps_both_jobs(self):
        workflow = (ROOT / '.github/workflows/check.yml').read_text()
        self.assertIn('git show "$BASE_SHA:scripts/pr-evidence.py"', workflow)
        self.assertIn('Check PR #{0} on {1}@{2}', workflow)
        self.assertIn('github.event.pull_request.head.repo.full_name == github.repository', workflow)
        for step in probe['COMPILED'].values():
            self.assertIn("needs.check.outputs.evidence == ''",
                          workflow.split('name: ' + step + '\n')[1].splitlines()[0])


if __name__ == '__main__':
    unittest.main()
