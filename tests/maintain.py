import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('maintainer', Path(__file__).resolve().parents[1] / 'scripts/maintain.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class GateTests(unittest.TestCase):
    def setUp(self):
        self.head = 'a' * 40
        self.pr = dict(state='open', draft=False, mergeable=True, mergeable_state='clean',
                       base=dict(ref='main', sha='b' * 40),
                       head=dict(sha=self.head, repo=dict(full_name=m.REPO)))
        self.run = dict(id=8, event='pull_request', path='.github/workflows/check.yml',
                        head_sha=self.head, status='completed', conclusion='success',
                        pull_requests=[dict(number=3, **self.pr)])
        self.jobs = dict(total_count=3, jobs=[dict(name=n, conclusion='success', status='completed')
                                              for n in ('check', 'PR tests', 'PR release')])

    def gate(self, reviewed=None, fresh=None):
        with patch.object(m, 'api', side_effect=[self.pr, dict(workflow_runs=[self.run]),
                          self.jobs, fresh or self.pr, dict(merged=True, sha='c' * 40)]) as api:
            m.pr_gate(3, reviewed)
            return api

    def test_read_only_default(self):
        self.assertEqual(self.gate().call_count, 4)

    def test_exact_head_sent(self):
        self.gate(self.head).assert_called_with('pulls/3/merge', '--method', 'PUT',
                                               '-f', 'sha=' + self.head, '-f', 'merge_method=merge')

    def test_wrong_reviewed_head(self):
        with self.assertRaisesRegex(ValueError, 'Reviewed head'):
            self.gate('d' * 40)

    def test_push_checks_never_authorize(self):
        self.run['event'] = 'push'
        with self.assertRaisesRegex(ValueError, 'No Check'):
            self.gate(self.head)

    def test_stale_run(self):
        self.run['pull_requests'][0]['base'] = dict(sha='e' * 40)
        with self.assertRaisesRegex(ValueError, 'No Check'):
            self.gate(self.head)

    def test_changed_base_at_merge(self):
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.gate(self.head, self.pr | dict(base=dict(sha='c' * 40)))

    def test_skip_failure_or_pending(self):
        for outcome in ('skipped', 'failure', None):
            self.jobs['jobs'][1]['conclusion'] = outcome
            with self.assertRaisesRegex(ValueError, 'PR tests'):
                self.gate(self.head)

    def test_missing_job(self):
        self.jobs['jobs'].pop()
        self.jobs['total_count'] -= 1
        with self.assertRaisesRegex(ValueError, 'PR release'):
            self.gate(self.head)

    def test_probe_only_run_is_not_a_release(self):
        with patch.object(m, 'api', side_effect=[
                self.run | dict(path='.github/workflows/update.yml', head_branch='main'),
                dict(total_count=0, jobs=[])]):
            with self.assertRaisesRegex(ValueError, 'Publish combined'):
                m.audit_release(8)


if __name__ == '__main__':
    unittest.main()
