"""Exercise notification handling without writing to GitHub."""
import base64
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import dots
import release_listing

STABLE = 'rust-v0.181.0'
ALPHA = 'rust-v0.182.0-alpha.5'


def response(nodes):
    return dict(data=dict(repository=dict(releases=dict(nodes=nodes, totalCount=len(nodes)))))


def result(payload, status=0, error=''):
    return subprocess.CompletedProcess([], status, json.dumps(payload), error)


class Discovery(unittest.TestCase):
    def setUp(self):
        self.nodes = [dict(tagName=STABLE, isDraft=False, isPrerelease=False),
                      dict(tagName=ALPHA, isDraft=False, isPrerelease=True)]
        self.discover = runpy.run_path(str(ROOT / 'scripts/probe-update.py'))['discover_releases']

    @patch.dict(os.environ, CODEX_COMPACT_RELEASES='1')
    def test_read_only_query(self):
        with patch('subprocess.run', return_value=result(response(self.nodes))) as run:
            rows = self.discover()
            self.assertEqual([r['tag_name'] for r in rows], [STABLE, ALPHA])
            self.assertTrue(rows[1]['prerelease'])
            self.assertEqual(run.call_args.args[0][:4], ['gh', 'api', 'graphql', '-f'])
            self.assertNotIn('mutation', release_listing.QUERY)

    @patch.dict(os.environ, CODEX_COMPACT_RELEASES='1')
    def test_refuse_partial_or_denied(self):
        short = response(self.nodes)
        short['data']['repository']['releases']['totalCount'] += 1
        for reply in [result(short), result(response(self.nodes) | {'errors': [{}]}),
                      result(response([None])), result(response([self.nodes[0] | {'isDraft': 0}])),
                      result({}, 1, 'gh: forbidden (HTTP 403)')]:
            with patch('subprocess.run', return_value=reply) as run:
                with self.assertRaises(ValueError):
                    self.discover()
                self.assertEqual(run.call_count, 1)

    @patch.dict(os.environ, CODEX_COMPACT_RELEASES='1')
    def test_rest_recovery(self):
        for failure in [subprocess.TimeoutExpired('gh', 20), result({}, 1, 'gh: timeout (HTTP 502)'),
                        result({}, 1, 'stream error: stream ID 1; CANCEL; received from peer')]:
            with patch('subprocess.run', side_effect=[failure, result([])]) as run:
                self.assertEqual(self.discover(), [])
                self.assertEqual(run.call_args.args[0][-1], 'repos/openai/codex/releases?per_page=100')


class Events(unittest.TestCase):
    def setUp(self):
        self.rows = [dict(tag_name=STABLE, draft=False, prerelease=False),
                     dict(tag_name=ALPHA, draft=False, prerelease=True)]
        self.pin = '0.180.0'
        self.history = []
        self.enterContext(patch.object(dots, 'listing', return_value=self.rows))
        self.enterContext(patch.object(dots, 'api', side_effect=self.read))
        self.post = self.enterContext(patch('subprocess.run'))

    def read(self, path):
        if path == 'contents/build.json?ref=main':
            return dict(content=base64.b64encode(json.dumps(dict(default_version=self.pin)).encode()))
        self.assertIn('branch=main', path)
        return dict(total_count=len(self.history), workflow_runs=self.history)

    def test_dry_run_and_rejected_events(self):
        self.assertIn('Would submit', dots.notify(STABLE))
        for tag in [STABLE + ';echo', 'v0.181.0', 'rust-v0.180.0', ALPHA[:-1]+'4', 'rust-v0.199.0']:
            self.assertEqual(dots.notify(tag, True), 'No dispatch')
        self.pin = '0.181.0'
        dots.notify(STABLE, True)
        self.post.assert_not_called()

    def test_latest_numeric_only(self):
        self.rows.append(self.rows[0] | dict(tag_name='rust-v0.181.1'))
        dots.notify(STABLE, True)
        self.post.assert_not_called()

    def test_busy_or_repeated(self):
        for status, title, tag in [('queued', 'another', STABLE), ('in_progress', 'another', ALPHA),
                                   ('completed', 'Update Codex (dots-0.181.0)', STABLE),
                                   ('completed', 'Alpha compatibility 0.182.0-alpha.5', ALPHA)]:
            self.history = [dict(status=status, display_title=title)]
            dots.notify(tag, True)
        self.post.assert_not_called()

    def test_dispatch_payloads(self):
        for tag, workflow, inputs in [(STABLE, 'update.yml', {'request_id': 'dots-0.181.0'}),
                                      (ALPHA, 'alpha-check.yml', {'version': '0.182.0-alpha.5'})]:
            dots.notify(tag, True)
            self.assertIn('repos/xunzhou/codex-nix/actions/workflows/'+workflow+'/dispatches',
                          self.post.call_args.args[0])
            self.assertEqual(json.loads(self.post.call_args.kwargs['input']), dict(ref='main', inputs=inputs))

    def test_uncertain_write_never_repeated(self):
        self.post.side_effect = subprocess.TimeoutExpired('gh', 30)
        with self.assertRaises(subprocess.TimeoutExpired):
            dots.notify(STABLE, True)
        self.assertEqual(self.post.call_count, 1)


if __name__ == '__main__':
    unittest.main()
