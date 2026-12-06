import importlib.util
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

spec = importlib.util.spec_from_file_location('lenz_plugin', Path(__file__).parents[1] / '__init__.py')
assert spec and spec.loader
plugin = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = plugin
spec.loader.exec_module(plugin)


class Context:
    def __init__(self, mode='normal'):
        self.mode = mode
        self.tools = {}
        self.schemas = {}
        self.skills = {}

    def get_config(self, key, default=None):
        return self.mode if key == 'mode' else default

    def register_skill(self, name, path, **kw):
        self.skills[name] = path

    def register_tool(self, *, name, toolset, schema, handler):
        self.tools[name] = handler
        self.schemas[name] = schema


class FakeResponse:
    def __init__(self, body, status=200, headers=None):
        self.body = body
        self.status = status
        self.headers = {'X-Lenz-API-Version': '2026-10-11', **(headers or {})}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, size=-1):
        return json.dumps(self.body).encode('utf-8')


class LenzUnifiedPluginTests(unittest.TestCase):
    def setUp(self):
        p = patch.object(plugin, '_get_secret', return_value='lenz_test_secret')
        p.start()
        self.addCleanup(p.stop)

    def test_register_exposes_lean_unified_toolset_with_no_blocking_hooks(self):
        ctx = Context('normal')
        plugin.register(ctx)
        self.assertEqual(
            set(ctx.tools.keys()),
            {'lenz_check', 'lenz_review', 'lenz_extract', 'lenz_status', 'lenz_usage'},
        )
        self.assertIn('verification', ctx.skills)

    def test_usage_returns_live_balance_and_mode_posture(self):
        usage_payload = {
            'http_status': 200,
            'data': {
                'plan_label': 'Plus',
                'credits': {'remaining': 269, 'resets_at': '2026-12-12T18:59:08+00:00'},
                'costs': {'verify': 1, 'assess': 1, 'citation': 1, 'math': 1, 'logic': 1, 'extract': 1},
                'extract': {'calls_today': 1, 'daily_limit': 1000},
            },
        }
        with patch.object(plugin, '_request', return_value=usage_payload) as req:
            out = plugin._run(Context('moderate'), 'usage', {})
            req.assert_called_once_with('GET', '/me/usage', timeout=30.0)
            self.assertEqual(out['mode'], 'moderate')
            self.assertEqual(out['mode_limits']['max_items_per_check'], 8)
            self.assertEqual(out['mode_limits']['max_checks_per_review'], 12)
            self.assertEqual(out['credits']['remaining'], 269)

    def test_check_sends_unified_payload_and_compacts_findings(self):
        api_reply = {
            'http_status': 200,
            'data': {
                'check_id': 'chk_123',
                'verifier': 'fact',
                'status': 'completed',
                'outcome': 'issues_found',
                'credits': {'charged': 2},
                'findings': [
                    {
                        'index': 0,
                        'verifier': 'fact',
                        'status': 'completed',
                        'is_issue': False,
                        'verdict': 'Accurate',
                        'confidence': 'high',
                        'statement': 'Earth has one natural moon.',
                        'rationale': 'Confirmed by planetary references.',
                        'suggestion': None,
                        'fact': {
                            'sources': [{'title': 'Moon Fact Sheet', 'url': 'https://nssdc.gsfc.nasa.gov/planetary/factsheet/moonfact.html', 'extra_bloat': 'ignored'}],
                            'url': None,
                            'coverage': {'status': 'covered'},
                        },
                    },
                    {
                        'index': 1,
                        'verifier': 'fact',
                        'status': 'completed',
                        'is_issue': True,
                        'verdict': 'Mostly inaccurate',
                        'confidence': 'medium',
                        'statement': 'JWST launched in 2019.',
                        'rationale': 'JWST launched on 25 December 2021.',
                        'suggestion': {'rewrite': 'JWST launched in December 2021.', 'edits': []},
                        'fact': {'sources': [], 'url': 'https://lenz.io/v/1', 'coverage': None},
                    },
                ],
            },
        }
        with patch.object(plugin, '_request', return_value=api_reply) as req:
            out = plugin._run(Context('normal'), 'check', {
                'statements': ['Earth has one natural moon.', 'JWST launched in 2019.'],
                'exclude_sources': ['example.com'],
            })
            method, path, body = req.call_args.args[:3]
            self.assertEqual((method, path), ('POST', '/check'))
            self.assertEqual(body['verifier'], 'fact')
            self.assertEqual(body['visibility'], 'private')
            self.assertEqual(body['webhook_url'], '')
            self.assertTrue(body['wait'])
            self.assertEqual(body['exclude_sources'], ['example.com'])
            self.assertEqual(len(body['items']), 2)
            self.assertEqual(out['charged'], 2)
            self.assertEqual(out['issues_count'], 1)
            self.assertEqual(out['findings'][0]['coverage'], 'covered')
            self.assertNotIn('extra_bloat', json.dumps(out))
            self.assertEqual(out['findings'][1]['rewrite'], 'JWST launched in December 2021.')

    def test_check_polls_202_in_call_without_burning_agent_turns(self):
        queued = {'http_status': 202, 'data': {'check_id': 'chk_async', 'status': 'running', 'poll_after_seconds': 2}}
        done = {'http_status': 200, 'data': {'check_id': 'chk_async', 'status': 'completed', 'outcome': 'clean', 'credits': {'charged': 1}, 'findings': []}}
        with patch.object(plugin, '_request', side_effect=[queued, done]) as req, patch.object(plugin, '_sleep_poll') as slp:
            out = plugin._run(Context('normal'), 'check', {'statements': ['Async claim.'], 'wait_seconds': 30})
            self.assertEqual(out['status'], 'completed')
            self.assertEqual(req.call_count, 2)
            self.assertEqual(req.call_args_list[1].args[:2], ('GET', '/checks/chk_async'))
            slp.assert_called_once()

    def test_mode_item_and_review_ceilings_prevent_runaway_fanout(self):
        with patch.object(plugin, '_request') as req:
            with self.assertRaisesRegex(ValueError, "allows up to 3"):
                plugin._run(Context('light'), 'check', {'statements': ['1', '2', '3', '4']})
            with self.assertRaisesRegex(ValueError, "between 1 and 5"):
                plugin._run(Context('light'), 'review', {'text': 'Draft.', 'max_checks': 20})
            req.assert_not_called()

    def test_review_uses_unified_max_checks_and_polls(self):
        accepted = {'http_status': 202, 'data': {'review_id': 'rev_1', 'status': 'queued'}}
        completed = {
            'http_status': 200,
            'data': {
                'review_id': 'rev_1',
                'status': 'completed',
                'outcome': 'clean',
                'credits': {'charged': 3},
                'findings': [],
                'unchecked': [{'index': 4, 'statement': 'Overflow item'}],
            },
        }
        with patch.object(plugin, '_request', side_effect=[accepted, completed]) as req, patch.object(plugin, '_sleep_poll'):
            out = plugin._run(Context('moderate'), 'review', {'text': 'Draft body.', 'max_checks': 6})
            body = req.call_args_list[0].args[2]
            self.assertEqual(body['max_checks'], 6)
            self.assertNotIn('escalate', body)
            self.assertEqual(body['visibility'], 'private')
            self.assertEqual(out['status'], 'completed')
            self.assertEqual(out['unchecked_count'], 1)

    def test_extract_reads_unified_statements(self):
        reply = {
            'http_status': 200,
            'data': {
                'status': 'ready',
                'language': 'en',
                'statements': [{'statement': 'First checkable claim.', 'positions': None}],
            },
        }
        with patch.object(plugin, '_request', return_value=reply) as req:
            out = plugin._run(Context('normal'), 'extract', {'text': 'Paragraph.', 'focus': 'dates'})
            self.assertEqual(req.call_args.args[1], '/extract')
            self.assertEqual(out['count'], 1)
            self.assertEqual(out['statements'], ['First checkable claim.'])

    def test_status_supports_check_review_and_cancel(self):
        with patch.object(plugin, '_request', return_value={'http_status': 200, 'data': {'check_id': 'c1', 'status': 'cancelled'}}) as req:
            out = plugin._run(Context('normal'), 'status', {'kind': 'check', 'id': 'c1', 'cancel': True})
            req.assert_called_once_with('POST', '/checks/c1/cancel', {}, timeout=30.0)
            self.assertEqual(out['status'], 'cancelled')
        with self.assertRaises(ValueError):
            plugin._run(Context('normal'), 'status', {'kind': 'review', 'id': '../bad'})

    def test_redirect_blocked_and_errors_never_leak_secret_or_body(self):
        handler = plugin._NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, 'Found', {}, 'https://evil.invalid'))
        err = HTTPError('https://lenz.io/api/v1/check', 429, 'Too Many', {'Retry-After': '12'}, io.BytesIO(b'lenz_test_secret'))
        with patch.object(plugin, '_open_request', side_effect=err):
            out = plugin._request('POST', '/check', {'items': []}, idempotency_key='0bdbb253-6a15-4b72-b5e5-b3a7346c3ea4')
            self.assertEqual(out['http_status'], 429)
            self.assertTrue(out['retryable'])
            self.assertEqual(out['retry_after_seconds'], 12)
            self.assertEqual(out['idempotency_key'], '0bdbb253-6a15-4b72-b5e5-b3a7346c3ea4')
            self.assertNotIn('lenz_test_secret', json.dumps(out))

    def test_auth_and_version_headers_sent(self):
        with patch.object(plugin, '_open_request', return_value=FakeResponse({'check_id': 'c2', 'status': 'completed'})) as opn:
            res = plugin._request('POST', '/check', {'items': [{'statement': 'ok'}]}, idempotency_key='0bdbb253-6a15-4b72-b5e5-b3a7346c3ea4')
            sent = opn.call_args.args[0]
            self.assertEqual(sent.get_header('Authorization'), 'Bearer lenz_test_secret')
            self.assertEqual(sent.get_header('X-lenz-api-version'), '2026-10-11')
            self.assertEqual(sent.get_header('Idempotency-key'), '0bdbb253-6a15-4b72-b5e5-b3a7346c3ea4')
            self.assertEqual(res['data']['check_id'], 'c2')


if __name__ == '__main__':
    unittest.main()
