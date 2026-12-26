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

    def test_incomplete_extractions_cannot_look_like_success(self):
        for data in ({}, {'status': 'ready'}, {'statements': []}, {'claims': 'text'},
                     {'statements': [{}]}, {'statements': [None]}, {'status': 'unexpected'},
                     {'status': 'no_match', 'statements': ['claim']}):
            for detail in ('compact', 'full'):
                with self.subTest(data=data, detail=detail), patch.object(plugin, '_request', return_value={'data': data}):
                    out = plugin._run(Context(), 'extract', {'text': 'Example', 'detail': detail})
                    self.assertFalse(out['verified'])
                    self.assertIn('idempotency_key', out)
                    self.assertNotIn('status', out)

    def test_explicit_empty_extractions_and_legacy_claims_are_preserved(self):
        for status in ('no_checkable_claim', 'no_match'):
            out = plugin._extraction_result({'status': status, 'statements': []}, 'key', False, 'compact')
            self.assertEqual((out['status'], out['count']), (status, 0))
        legacy = {'claims': [{'claim': 'Older claim.'}]}
        self.assertEqual(plugin._extraction_result(legacy, 'key', False, 'compact')['statements'], ['Older claim.'])
        located = {'statement': 'A fact.', 'positions': [[0, 7]]}
        out = plugin._extraction_result({'statements': [located]}, 'key', True, 'compact')
        self.assertEqual(out['statements'], [located])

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

    def test_conflict_before_job_id_reuses_key_without_suggesting_a_status_poll(self):
        key = '0bdbb253-6a15-4b72-b5e5-b3a7346c3ea4'
        for action, args in (('check', {'statements': ['Claim']}), ('review', {'text': 'Draft'}), ('extract', {'text': 'Draft'})):
            conflict = HTTPError('https://lenz.io/api/v1/' + action, 409, 'Conflict', {}, io.BytesIO())
            with self.subTest(action=action), patch.object(plugin, '_open_request', side_effect=conflict) as opn:
                out = plugin._run(Context(), action, {**args, 'idempotency_key': key})
                opn.assert_called_once()
                self.assertTrue(out['retryable'])
                self.assertEqual(out['idempotency_key'], key)
                self.assertIn('same input', out['error'])
                self.assertNotIn('poll', out['error'])
                self.assertNotIn('next', out)

    def test_false_string_never_cancels_or_changes_other_boolean_options(self):
        with patch.object(plugin, '_request', return_value={'error': 'unexpected request'}) as req:
            for action, args in (
                ('status', {'kind': 'check', 'id': 'c1', 'cancel': 'false'}),
                ('review', {'text': 'A draft', 'suggest_edits': 1}),
                ('check', {'statements': ['A claim'], 'suggest_rewrite': 'false'}),
                ('extract', {'text': 'A draft', 'locate': 'no'}),
            ):
                with self.subTest(action=action), self.assertRaisesRegex(ValueError, 'boolean'):
                    plugin._run(Context(), action, args)
            req.assert_not_called()

    def test_compact_result_preserves_needs_review_warnings_and_triage(self):
        warning = {'code': 'input_truncated', 'message': 'Partial coverage'}
        data = {'status': 'completed', 'result': 'needs_review', 'outcome': 'clean',
                'warnings': [warning], 'findings': [
                    {'triage': 'review', 'is_issue': False, 'item_id': 'i1'}]}
        out = plugin._format_response({'data': data}, 'compact')
        self.assertEqual(out['result'], 'needs_review')
        self.assertEqual(out['warnings'], [warning])
        self.assertEqual(out['findings'][0]['triage'], 'review')
        self.assertEqual(out['findings'][0]['item_id'], 'i1')

    def test_poll_error_keeps_job_and_original_retry_key(self):
        key = '0bdbb253-6a15-4b72-b5e5-b3a7346c3ea4'
        queued = {'http_status': 202, 'data': {'review_id': 'r_123', 'status': 'queued'}}
        failed = {'error': 'Temporary failure', 'retryable': True, 'verified': False}
        with patch.object(plugin, '_request', side_effect=[queued, failed]), patch.object(plugin, '_sleep_poll'):
            out = plugin._run(Context(), 'review', {'text': 'Draft', 'idempotency_key': key})
        self.assertEqual(out['idempotency_key'], key)
        self.assertEqual(out['next'], {'tool': 'lenz_status', 'kind': 'review', 'id': 'r_123'})
        self.assertFalse(out['verified'])

    def test_poll_deadline_does_not_start_another_get_after_sleep(self):
        initial = {'data': {'check_id': 'c', 'status': 'queued', 'poll_after_seconds': 4}}
        with patch.object(plugin, '_request') as req, patch.object(plugin, '_sleep_poll'), \
                patch.object(plugin.time, 'monotonic', side_effect=[0, 0, 0, 1, 1]):
            result = plugin._poll_until_done('/checks/c', initial, plugin._TERMINAL_CHECK, 1)
        req.assert_not_called()
        self.assertEqual(result, initial)

    def test_malformed_async_submission_does_not_lose_retry_key_or_poll(self):
        for job in (None, ['job'], '../bad', 'c?q'):
            initial = {'http_status': 202, 'data': {'status': 'queued', 'check_id': job}}
            with self.subTest(job=job), patch.object(plugin, '_request', return_value=initial) as req:
                out = plugin._run(Context(), 'check', {'statements': ['Verify this.'], 'wait_seconds': 0})
                req.assert_called_once()
                self.assertFalse(out['verified'])
                self.assertIn('idempotency_key', out)
                self.assertNotIn('next', out)

    def test_review_index_and_verifier_require_valid_check_context(self):
        with patch.object(plugin, '_request', return_value={'error': 'unexpected request'}) as req:
            for args in ({'items': [{'review_index': 0}]}, {'statements': ['claim'], 'verifier': 'visual'}):
                with self.assertRaises(ValueError):
                    plugin._run(Context(), 'check', args)
            req.assert_not_called()

    def test_needs_input_verification_does_not_poll_forever(self):
        response = {'data': {'task_id': 't', 'status': 'needs_input', 'reason': 'Ambiguous claim'}}
        with patch.object(plugin, '_request', return_value=response) as req:
            out = plugin._run(Context(), 'status', {'id': 't', 'kind': 'verification'})
        req.assert_called_once()
        self.assertEqual(out['reason'], 'Ambiguous claim')
        self.assertNotIn('next', out)

    def test_status_failure_keeps_the_validated_job_and_safe_continuation(self):
        failure = {'error': 'Temporary error', 'verified': False, 'retryable': True}
        queued = {'data': {'check_id': 'c1', 'status': 'queued'}}
        for responses in ([failure], [queued, failure]):
            with self.subTest(requests=len(responses)), patch.object(plugin, '_request', side_effect=responses), patch.object(plugin, '_sleep_poll'):
                out = plugin._run(Context(), 'status', {'kind': 'check', 'id': 'c1'})
                self.assertEqual(out['check_id'], 'c1')
                self.assertEqual(out['next'], {'tool': 'lenz_status', 'kind': 'check', 'id': 'c1'})
                self.assertFalse(out['verified'])

    def test_incomplete_completion_preserves_job_but_never_supplies_a_verdict(self):
        for kind in ('check', 'review'):
            field = f'{kind}_id'
            for detail in ('compact', 'full'):
                for extra in ({}, {'result': None, 'outcome': None}, {'result': [], 'outcome': 'clean'},
                              {'result': 'unknown'}, {'outcome': {}}):
                    data = {field: 'job', 'status': 'completed', **extra}
                    with self.subTest(kind=kind, detail=detail, fields=extra), patch.object(plugin, '_request', return_value={'data': data}):
                        out = plugin._run(Context(), 'status', {'kind': kind, 'id': 'job', 'detail': detail})
                        self.assertEqual(out[field], 'job')
                        self.assertFalse(out['verified'])
                        self.assertIn('error', out)
                        self.assertNotIn('next', out)
                        self.assertNotIn('outcome', out)
                out = plugin._submission_result({'data': {field: 'job', 'status': 'completed'}}, kind, 'key', 0, detail)
                self.assertEqual(out['idempotency_key'], 'key')
                self.assertFalse(out['verified'])

    def test_unrecognized_job_state_does_not_start_polling(self):
        for status in (None, 'unknown'):
            with self.subTest(status=status), patch.object(plugin, '_request', return_value={'data': {'status': status}}) as req:
                out = plugin._run(Context(), 'status', {'kind': 'check', 'id': 'job'})
                req.assert_called_once()
                self.assertFalse(out['verified'])
                self.assertNotIn('next', out)

    def test_permanent_status_failures_keep_job_without_prompting_another_request(self):
        for status in (403, 404, 422, 502):
            for detail in ('compact', 'full'):
                error = HTTPError('https://lenz.io/api/v1/checks/c1', status, 'Unavailable', {}, io.BytesIO())
                with self.subTest(status=status, detail=detail), patch.object(plugin, '_open_request', side_effect=error) as opn:
                    out = plugin._run(Context(), 'status', {'kind': 'check', 'id': 'c1', 'detail': detail})
                    opn.assert_called_once()
                    self.assertEqual(out['check_id'], 'c1')
                    self.assertEqual(out['http_status'], status)
                    self.assertFalse(out['verified'])
                    self.assertFalse(out['retryable'])
                    self.assertNotIn('next', out)

    def test_full_running_job_preserves_data_and_resume_action(self):
        for kind, field in (('check', 'check_id'), ('review', 'review_id'), ('verification', 'task_id')):
            response = {'data': {field: 'job_2', 'status': 'running', 'progress': 7}}
            with self.subTest(kind=kind), patch.object(plugin, '_request', return_value=response):
                out = plugin._run(Context(), 'status', {'kind': kind, 'id': 'job_2', 'wait_seconds': 0, 'detail': 'full'})
                self.assertEqual(out['progress'], 7)
                self.assertEqual(out['next'], {'tool': 'lenz_status', 'kind': kind, 'id': 'job_2'})

    def test_status_rejects_unrelated_job_and_keeps_original_id(self):
        data = {'status': 'completed', 'review_id': 'other', 'outcome': 'clean'}
        with patch.object(plugin, '_request', return_value={'data': data}):
            out = plugin._run(Context(), 'status', {'kind': 'review', 'id': 'mine'})
            self.assertFalse(out['verified'])
            self.assertEqual(out['review_id'], 'mine')
            self.assertNotIn('outcome', out)

    def test_full_submission_includes_original_key_and_status_action(self):
        initial = {'data': {'check_id': 'c', 'status': 'queued'}, 'http_status': 202}
        with patch.object(plugin, '_request', return_value=initial) as req:
            out = plugin._run(Context(), 'check', {'statements': ['Example'], 'wait_seconds': 0, 'detail': 'full'})
            self.assertEqual(out['next']['id'], 'c')
            self.assertEqual(out['idempotency_key'], req.call_args.kwargs['idempotency_key'])

    def test_extract_only_sends_supported_fields_and_keeps_retry_key(self):
        failure = {'error': 'Temporary error', 'verified': False, 'retryable': True}
        with patch.object(plugin, '_request', return_value=failure) as req:
            out = plugin._run(Context(), 'extract', {'text': 'Example', 'focus': 'dates', 'language': 'en'})
            self.assertEqual(req.call_args.args[2], {'text': 'Example', 'focus': 'dates', 'language': 'en', 'locate': False})
            self.assertEqual(out['idempotency_key'], req.call_args.kwargs['idempotency_key'])

    def test_account_tool_preserves_existing_fields_and_reads_current_mode(self):
        ctx = Context('light')
        plugin.register(ctx)
        data = {'plan_label': 'test-plan', 'costs': {'verify': 2}, 'credits': {'remaining': 9}, 'extract': {'calls_today': 0}}
        with patch.object(plugin, '_request', return_value={'data': data}) as req:
            for mode in ('light', 'heavy'):
                ctx.mode = mode
                out = json.loads(ctx.tools['lenz_usage']({}))
                self.assertEqual(out['mode'], mode)
                self.assertEqual(out['plan'], data['plan_label'])
                for key in ('costs', 'credits', 'extract'):
                    self.assertEqual(out[key], data[key])
            self.assertEqual(req.call_count, 2)

    def test_missing_or_invalid_profile_key_prevents_network_calls(self):
        ctx = Context()
        plugin.register(ctx)
        with patch.object(plugin, '_open_request') as opn:
            for key in ('', 'invalid key', 'nonasciï'):
                with patch.object(plugin, '_get_secret', return_value=key):
                    out = json.loads(ctx.tools['lenz_usage']({}))
                    self.assertFalse(out['verified'])
            opn.assert_not_called()

    def test_unknown_response_contract_retains_job_and_never_accepts_verdict(self):
        for reply in (FakeResponse({'status': []}), FakeResponse({'outcome': 'clean'}, headers={'X-Lenz-API-Version': 'other'})):
            with self.subTest(reply=reply), patch.object(plugin, '_open_request', return_value=reply):
                out = plugin._run(Context(), 'status', {'kind': 'check', 'id': 'abc'})
                self.assertFalse(out['verified'])
                self.assertNotIn('outcome', out)
                self.assertEqual(out['check_id'], 'abc')
                self.assertNotIn('next', out)


class ProfileIntegrationTests(unittest.TestCase):
    def test_tool_looks_up_each_profiles_own_key(self):
        try:
            from agent.secret_scope import reset_secret_scope, set_secret_scope
        except ImportError:
            self.skipTest('Hermes Agent is required for profile integration')
        ctx = Context()
        plugin.register(ctx)
        with patch.object(plugin, '_open_request', return_value=FakeResponse({})) as opn:
            for key in ('profile-one-test', 'profile-two-test'):
                token = set_secret_scope({'LENZ_API_KEY': key})
                try:
                    reply = ctx.tools['lenz_usage']({})
                    self.assertEqual(opn.call_args.args[0].get_header('Authorization'), 'Bearer ' + key)
                    self.assertNotIn(key, reply)
                finally:
                    reset_secret_scope(token)


if __name__ == '__main__':
    unittest.main()
