#!/usr/bin/env python3
from contextlib import redirect_stdout
import hashlib
from io import StringIO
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
            self.assertEqual(route.select(api, {}), (0, 'No eligible runner was idle.'))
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
            with patch.dict(route.os.environ, env, clear=True), patch.object(route, 'Actions', return_value=api), \
                    patch.object(route, 'monitor', side_effect=observed):
                if error:
                    with self.assertRaises(error), redirect_stdout(StringIO()):
                        route.main('select')
                    self.assertFalse(output.exists())
                else:
                    with redirect_stdout(StringIO()) as log:
                        route.main('select')
                    expected = 'artifact import' if result else 'Using hosted fallback'
                    self.assertIn(expected, log.getvalue())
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

    def test_cancelled_validation_emits_sanitized_advice_only_for_verified_idle_child(self):
        api = Mock()
        terminal = run(conclusion='cancelled', created_at='2026-12-26T07:00:03Z')
        steps = [dict(name=name, status='completed', conclusion=status) for name, status in (
            ('Verify trusted base', 'success'), ('Restore candidate', 'success'),
            ('Build candidate', 'cancelled'), ('private-worker-name', 'skipped'))]
        child = job(steps=steps, conclusion='cancelled')
        idle = dict(total_count=1, workflow_runs=[terminal])
        successor = run(status='in_progress', run_attempt=2)
        for listing, interrupted, eligible in (
                (idle, True, True), (idle, False, False), (route.Unavailable(), True, False),
                (dict(total_count=2, workflow_runs=[terminal]), True, False),
                (dict(total_count=1, workflow_runs=[successor]), True, False),
                (dict(total_count=2, workflow_runs=[terminal, successor]), True, False)):
            api.request.side_effect = [terminal, listing]
            api.validation_interrupted.return_value = interrupted
            with self.assertRaises(route.IntegrityError) as error:
                route.completed_result(api, 12, terminal['display_title'], child)
            receipt = str(error.exception)
            self.assertIn('terminal=cancelled first_step=build hosted_recovery=no', receipt)
            self.assertEqual('retry=failed-jobs' in receipt, eligible)
            self.assertNotIn('private-worker-name', receipt)
            self.assertNotIn(str(child['id']), receipt)
        api.request.side_effect = [successor]
        with self.assertRaises(route.Indeterminate):
            route.completed_result(api, 12, terminal['display_title'], child)

    def test_shutdown_markers_must_be_complete_ordered_and_unique(self):
        api = route.Actions('example/builder', 'private-token')
        markers = [
            b'##[start-action display=Run validation suites;id=__self.__run]',
            b'##[error]The runner has received a shutdown signal.',
            b'##[end-action id=__self.__run;outcome=cancelled;conclusion=cancelled;',
            b'##[start-action display=Build, test, and prepare both release formats;id=__self.__run_4]',
            b'##[end-action id=__self.__run_4;outcome=skipped;conclusion=skipped;',
        ]
        with patch.object(route.subprocess, 'run') as curl:
            for lines, expected in ((markers, True), (markers[:-1], False), (markers[::-1], False),
                                    (markers + [markers[0]], False)):
                curl.return_value = Mock(returncode=0, stdout=b'\n'.join(
                    b'2026-12-26T07:00:15.123Z ' + line for line in lines))
                self.assertEqual(api.validation_interrupted(55), expected)
                self.assertNotIn('private-token', str(curl.call_args.args))
            curl.return_value.returncode = 22
            self.assertFalse(api.validation_interrupted(55))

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

    def test_public_history_ignores_probes_current_run_and_other_jobs(self):
        def sample(i, duration=10):
            return dict(id=i, run_started_at='2026-12-01T00:00:00Z',
                        updated_at=f'2026-12-01T00:{duration:02}:00Z')
        runs = dict(workflow_runs=[sample(45), sample(44, 0), sample(43), sample(42)])
        for imported, hosted, expected in [('skipped', 'success', ('hosted', 42)),
                                            ('success', 'skipped', ('import', 42)),
                                            ('skipped', 'skipped', None)]:
            steps = [dict(name='Import verified build artifacts', conclusion=imported),
                     dict(name='Install Nix', conclusion=hosted)]
            api = Mock()
            api.request.side_effect = [runs, dict(jobs=[job(steps=steps)]),
                dict(jobs=[job(name='Build once and prepare both release formats', steps=steps)])]
            self.assertEqual(route.previous_public_route(api, 45), expected)
            self.assertEqual([call.args[0] for call in api.request.call_args_list],
                             ['/actions/workflows/update.yml/runs?branch=main&status=success&per_page=100',
                              '/actions/runs/43/jobs', '/actions/runs/42/jobs'])

    def test_public_history_is_bounded(self):
        api = Mock()
        runs = dict(workflow_runs=[dict(id=i, run_started_at='2026-12-01T00:00:00Z',
                                       updated_at='2026-12-01T01:00:00Z') for i in range(1, 101)])
        api.request.side_effect = [runs] + [dict(jobs=[])] * 4
        self.assertIsNone(route.previous_public_route(api, 999))
        self.assertEqual(api.request.call_count, 5)
        for call in api.request.call_args_list:
            self.assertEqual(call.kwargs, dict(attempts=1, timeout=3))

    def test_hosted_reporting_is_optional_and_excludes_service_metadata(self):
        for history, expected in [(('hosted', 41), '::warning::'),
                                  (('import', 41), '::notice::'),
                                  (route.Unavailable('sensitive'), 'history unavailable')]:
            with tempfile.TemporaryDirectory() as directory:
                summary = Path(directory) / 'summary'
                output = Path(directory) / 'outputs'
                env = dict(BUILD_REPOSITORY='sensitive/service', BUILD_DISPATCH_TOKEN='sensitive',
                           SOURCE_RUN_ID='42', SOURCE_BASE=SHA, SOURCE_SHA=SHA, GITHUB_RUN_ATTEMPT='1',
                           BUNDLE_SHA256='', VERSION=VERSION, GITHUB_OUTPUT=str(output),
                           ROUTE_HISTORY_TOKEN='public-test', GITHUB_STEP_SUMMARY=str(summary))
                log = StringIO()
                with patch.dict(route.os.environ, env, clear=True), redirect_stdout(log), \
                        patch.object(route.Actions, 'runners', return_value=[runner(busy=True)]), \
                        patch.object(route, 'previous_public_route', side_effect=[history]) as previous:
                    route.main('select')
                api, current = previous.call_args.args
                self.assertEqual(current, 42)
                self.assertEqual(api.root, 'https://api.github.com/repos/xunzhou/codex-nix')
                self.assertEqual(api.headers['Authorization'], 'Bearer public-test')
                self.assertEqual(output.read_text(), 'run_id=0\n')
                self.assertIn(expected, log.getvalue())
                self.assertIn('Using hosted fallback', summary.read_text())
                self.assertEqual('public run 41' in summary.read_text(), expected == '::warning::')
                for value in ('sensitive', 'public-test', SHA):
                    self.assertNotIn(value, summary.read_text() + log.getvalue())

    def test_default_hosted_and_import_do_not_query_history(self):
        with patch.object(route, 'previous_public_route') as previous, redirect_stdout(StringIO()) as log:
            route.report_route({}, 0, 'Default.')
            route.report_route(dict(BUILD_REPOSITORY='example/build', BUILD_DISPATCH_TOKEN='fixture',
                                    GITHUB_STEP_SUMMARY='/dev/null/missing'), 123, 'Complete.')
            previous.assert_not_called()
            self.assertNotIn('123', log.getvalue())
            self.assertIn('artifact import', log.getvalue())
            self.assertIn('summary unavailable', log.getvalue())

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
