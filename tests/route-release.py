#!/usr/bin/env python3
import hashlib
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('route', ROOT / 'scripts/route-release.py')
route = importlib.util.module_from_spec(spec)
spec.loader.exec_module(route)

SHA = 'a' * 40
VERSION = '0.171.0'
TAG = 'codex-codex-v' + VERSION + '-' + 'b' * 16 + '-' + 'c' * 16


def runner(status='online', busy=False, enabled=True):
    labels = ['release-build'] if enabled else []
    return dict(id=5, status=status, busy=busy, labels=[{'name': name} for name in labels])


def job(status='completed', conclusion='success', steps=(), **changes):
    return {'id': 55, 'run_id': 12, 'run_attempt': 1, 'name': 'build', 'runner_id': 5,
            'status': status, 'conclusion': conclusion, 'steps': list(steps), **changes}


def run(**changes):
    return {'id': 12, 'run_attempt': 1, 'status': 'completed', 'conclusion': 'success',
            'display_title': 'Source 42 attempt 2', **changes}


def checkout_steps():
    return [dict(name=name, status='completed', conclusion=conclusion) for name, conclusion in (
        ('Checkout candidate source', 'failure'), ('Allow hosted recovery', 'success'),
        ('Verify trusted base', 'skipped'), ('Restore candidate', 'skipped'), ('Build candidate', 'skipped'))]


class RoutingTests(unittest.TestCase):
    def test_availability(self):
        self.assertTrue(route.available(runner()))
        for other in (runner(enabled=False), runner(busy=True), runner(status='offline')):
            api = Mock()
            api.runners.return_value = [other]
            self.assertEqual(route.select(api, {}), 0)
            api.request.assert_not_called()

    def run_selection(self, snapshots, *, runs=None, dispatch=None, runners=None, error=None, result=12):
        api = Mock()
        if runners is None:
            api.runners.return_value = [runner()]
        else:
            api.runners.side_effect = runners
        def pop(values):
            value = values.pop(0) if len(values) > 1 else values[0]
            if isinstance(value, BaseException):
                raise value
            return value
        if runs is None:
            runs = [run()]
        def request(path, body=None):
            if path.endswith('/dispatches'):
                self.assertEqual(body['inputs']['source_attempt'], '2')
                self.assertEqual(body['inputs']['source_run_id'], '42')
                return pop([{'workflow_run_id': 12} if dispatch is None else dispatch])
            if path == '/actions/runs/12/attempts/1/jobs':
                return pop(snapshots)
            if path == '/actions/runs/12':
                return pop(runs)
            self.fail('Unexpected request: ' + path)
        api.request.side_effect = request
        elapsed = 0
        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds
        monitor = route.monitor
        def observed(client, run_id, title):
            return monitor(client, run_id, title, clock=lambda: elapsed, sleep=advance)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'outputs'
            env = dict(BUILD_REPOSITORY='example/builder', BUILD_DISPATCH_TOKEN='fixture',
                       SOURCE_RUN_ID='42', SOURCE_BASE=SHA, SOURCE_SHA=SHA, GITHUB_RUN_ATTEMPT='2',
                       BUNDLE_SHA256='b' * 64, VERSION=VERSION, GITHUB_OUTPUT=str(output))
            with patch.dict(route.os.environ, env), patch.object(route, 'Actions', return_value=api), \
                    patch.object(route, 'monitor', side_effect=observed):
                if error:
                    with self.assertRaises(error):
                        route.main('select')
                    self.assertFalse(output.exists())
                else:
                    route.main('select')
                    self.assertEqual(output.read_text(), f'run_id={result}\n')
        self.assertEqual(sum(c.args[0].endswith('/dispatches') for c in api.request.call_args_list), 1)
        api.cancel.assert_not_called()
        return elapsed

    def test_verified_terminal_checkout_failure_selects_hosted_once(self):
        failed = job(conclusion='failure', steps=checkout_steps())
        running = dict(failed, status='in_progress', conclusion=None)
        self.assertEqual(self.run_selection([{'jobs': [running]}, {'jobs': [failed]}], result=0,
                         runs=[run(status='in_progress', conclusion=None), run(conclusion='failure')]), 20)

    def test_candidate_download_only_can_recover_after_terminal_failure(self):
        steps = checkout_steps()
        steps[0]['conclusion'] = 'success'
        steps[1]['conclusion'] = 'skipped'
        steps[2]['conclusion'] = 'success'
        steps.append(dict(name='Download candidate', status='completed', conclusion='failure'))
        self.run_selection([{'jobs': [job(conclusion='failure', steps=steps)]}],
                           runs=[run(conclusion='failure')], result=0)

    def test_terminal_unclassified_or_mixed_failures_stop(self):
        for index in range(len(checkout_steps())):
            for change in ({'conclusion': 'cancelled'}, {'status': 'in_progress'}, {'name': 'Other'}):
                steps = checkout_steps()
                steps[index].update(change)
                self.run_selection([{'jobs': [job(conclusion='failure', steps=steps)]}],
                                   error=route.IntegrityError)
        for name in ('Build candidate', 'Verify trusted base', 'Restore candidate', 'Download candidate'):
            steps = checkout_steps() + [dict(name=name, status='completed', conclusion='failure')]
            self.run_selection([{'jobs': [job(conclusion='failure', steps=steps)]}], error=route.IntegrityError)
        for conclusion in ('failure', 'cancelled', 'timed_out'):
            self.run_selection([{'jobs': [job(conclusion=conclusion)]}], error=route.IntegrityError)

    def test_unverified_workflow_or_job_identity_never_falls_back(self):
        failed = job(conclusion='failure', steps=checkout_steps())
        for change in ({'id': 13}, {'run_attempt': 2}, {'display_title': 'Source 42 attempt 1'},
                       {'status': 'in_progress'}, {'conclusion': 'success'}):
            snapshot = run(**({'conclusion': 'failure'} | change))
            self.run_selection([{'jobs': [failed]}], runs=[snapshot], error=route.Indeterminate)
        for change in ({'run_id': 13}, {'run_attempt': 2}):
            self.run_selection([{'jobs': [dict(failed, **change)]}], runs=[run(conclusion='failure')],
                               error=route.Indeterminate)

    def test_ambiguous_dispatch_never_emits_hosted_selection(self):
        for response in (route.Unavailable(), {}, [], {'workflow_run_id': False}, {'workflow_run_id': 0}):
            self.run_selection([], dispatch=response, error=route.Indeterminate)

    def test_unassigned_or_disconnected_build_never_falls_back(self):
        self.assertEqual(self.run_selection([{'jobs': [job(status='queued', conclusion=None)]}],
                                            error=route.Indeterminate), 120)
        running = {'jobs': [job(status='in_progress', conclusion=None)]}
        self.assertEqual(self.run_selection([running], runners=[[runner()]] + [[runner('offline')]] * 10,
                                            error=route.Indeterminate), 90)
        self.assertEqual(self.run_selection([running], runners=[[runner()]] + [route.Unavailable()] * 13,
                                            error=route.Indeterminate), 120)

    def test_cancels_selected_build_when_parent_stops(self):
        api = Mock()
        api.runners.return_value = [runner()]
        api.request.return_value = {'workflow_run_id': 12}
        with patch.object(route, 'monitor', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            route.select(api, dict(source_run_id='42', source_attempt='2'))
        api.cancel.assert_called_once_with(12)

    def test_incomplete_snapshots_then_valid_build_do_not_cancel_or_redispatch(self):
        self.assertEqual(self.run_selection([
            {'jobs': [None]}, {'jobs': []}, {'jobs': [job()], 'total_count': 2}, {'jobs': [job()]}],
            runs=[run(status='in_progress', conclusion=None), run()]), 30)

    def test_persistent_untrustworthy_snapshot_never_falls_back(self):
        for snapshot in (route.Unavailable(), None, {}, {'jobs': None}, {'jobs': [None]}, {'jobs': []},
                         {'jobs': [{'name': 'build', 'status': 'completed', 'conclusion': 'success'}]}):
            with self.subTest(snapshot=snapshot):
                self.assertEqual(self.run_selection([snapshot], runs=[run(status='in_progress', conclusion=None)],
                                                    error=route.Indeterminate), 120)

    def test_transient_observation_error_recovers_without_fallback(self):
        self.assertEqual(self.run_selection([route.Unavailable(), {'jobs': [job()]}]), 10)

    def test_assigned_build_is_not_cancelled_after_snapshot_loss(self):
        running = job(status='in_progress', conclusion=None)
        self.assertEqual(self.run_selection([{'jobs': [running]}, {'jobs': [None]}],
                                           error=route.Indeterminate), 130)

    def test_complete_missing_job_and_ambiguous_identity_fail_closed(self):
        self.run_selection([{'jobs': []}], error=route.IntegrityError)
        self.run_selection([{'jobs': [job(), job()]}], error=route.IntegrityError)

    def test_import_digest_provenance_and_inventory_before_promoting_either_set(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            items = []
            for kind, names in [('nix', [TAG + suffix for suffix in
                                        ('-x86_64-linux.nar.zst', '-manifest.json', '-SHA256SUMS')]),
                                ('native', ['codex-native-' + VERSION + '-' + 'd' * 64 + '-linux-x86_64.tar.gz'])]:
                artifact_id = len(items) + 1
                archive = root / str(artifact_id)
                with zipfile.ZipFile(archive, 'w') as z:
                    for name in names:
                        z.writestr(name, b'bytes')
                items.append(dict(id=artifact_id, name=kind + '-' + SHA, expired=False,
                                  workflow_run={'id': 12}, digest='sha256:' + hashlib.sha256(archive.read_bytes()).hexdigest()))
            api = Mock()
            api.request.return_value = {'artifacts': items}
            api.download.side_effect = lambda i, path: path.write_bytes((root / str(i)).read_bytes())
            with self.assertRaises(route.IntegrityError):
                route.import_assets(api, 13, SHA, VERSION, root)
            with self.assertRaises(route.IntegrityError):
                route.import_assets(api, 12, 'other', VERSION, root)
            with patch.dict(items[1], digest='incorrect'), self.assertRaises(route.IntegrityError):
                route.import_assets(api, 12, SHA, VERSION, root)
            self.assertFalse((root / 'nix-assets').exists())
            with zipfile.ZipFile(root / 'unsafe', 'w') as z:
                z.writestr('../escape', b'bytes')
            with self.assertRaises(route.IntegrityError):
                route.unpack(root / 'unsafe', 'native', root / 'bad', VERSION)
            route.import_assets(api, 12, SHA, VERSION, root)
            self.assertEqual(len(list((root / 'nix-assets').iterdir())), 3)
            self.assertEqual(len(list((root / 'native-assets').iterdir())), 1)


if __name__ == '__main__':
    unittest.main()
