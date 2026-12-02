"""The model can ask for approval, never supply it."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_lenz import Context, plugin


class RegisteredContext(Context):
    profile_name = 'default'

    def __init__(self):
        super().__init__()
        self.hooks, self.tools, self.schemas, self.commands = {}, {}, {}, {}

    def register_command(self, name, handler, **kwargs):
        self.commands[name] = handler

    def ask_choice(self, question, choices):
        return None

    def register_hook(self, name, fn):
        self.hooks[name] = fn

    def register_skill(self, *args, **kwargs):
        pass

    def register_tool(self, *, name, toolset, schema, handler):
        self.tools[name] = handler
        self.schemas[name] = schema

    def session_source(self): return 'gui'
    def in_delegated_child(self, *, include_subprocesses=False): return False
    def fork_origin(self): return ''
    def turn_origin(self): return None
    def current_cron_execution(self): return None


class Consent(unittest.TestCase):
    def setUp(self):
        self.ctx = RegisteredContext()
        plugin.register(self.ctx)
        self.host = {'session_id': 'sess', 'task_id': 'task', 'turn_id': 'turn', 'tool_call_id': 'call'}
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for fixture in (patch.object(plugin, '_state_dir', return_value=Path(tmp.name)),
                        patch.object(plugin, '_get_secret', return_value='fixture'),
                        patch.object(plugin, '_request', side_effect=self.peer)):
            fixture.start()
            self.addCleanup(fixture.stop)
        self.posts = []

    def peer(self, method, path, body=None, **kw):
        if method == 'GET':
            return {'data': {'credits': {'remaining': 500, 'resets_at': '2090-01-01T00:00:00Z'},
                             'costs': {'extract': 0, 'assess': 1, 'verify': 10, 'citation': 1},
                             'cost_options': {'verify': {'depth': {'low': 5, 'standard': 10}}}}}
        self.posts.append((path, body))
        return {'data': {'status': 'queued', 'review_id': 'synthetic-review'}}

    def call(self, name, args, **override):
        host = dict(self.host, **override)
        return json.loads(self.ctx.tools[name](args, task_id=host['task_id'], session_id=host['session_id']))

    def submit_args(self, name, content):
        preview = self.call(name, content)
        self.assertEqual(preview['payload'].get('text', preview['payload'].get('claims')), next(iter(content.values())))
        self.assertFalse(preview['sent'])
        return dict(content, idempotency_key=preview['idempotency_key'], approved_credits=preview['maximum_credits'])

    def request(self, name, args, **override):
        return self.ctx.hooks['pre_tool_call'](name, args, **dict(self.host, **override))

    def answer(self, directive, choice='once', **override):
        self.ctx.hooks['post_approval_response'](pattern_key='plugin_rule:' + directive['rule_key'], choice=choice,
                                                 **dict(self.host, **override))

    def test_model_fields_and_missing_event_cannot_send_even_for_free(self):
        args = self.submit_args('lenz_extract', {'text': 'Synthetic sample'})
        self.assertIn('error', self.call('lenz_extract', args))
        prompt = self.request('lenz_extract', args)
        self.assertEqual(prompt['action'], 'approve')
        self.assertIn('0 credits', prompt['message'])
        self.assertIn('https://lenz.io/api/v1/extract', prompt['message'])
        self.assertIn('Synthetic sample', prompt['message'])
        self.assertIn('error', self.call('lenz_extract', args))
        plugin._request.assert_not_called()

    def test_all_content_operations_prompt_and_send_exactly_once(self):
        for name, content, path in [('lenz_extract', {'text': 'Synthetic extract'}, '/extract'),
                                    ('lenz_assess', {'claims': ['Synthetic assessment']}, '/assess'),
                                    ('lenz_verify', {'claim': 'Synthetic deep check'}, '/review'),
                                    ('lenz_review', {'text': 'Synthetic draft'}, '/review')]:
            with self.subTest(name=name):
                args = self.submit_args(name, content) if name != 'lenz_verify' else self.verify_args(content)
                prompt = self.request(name, args)
                self.answer(prompt)
                self.assertNotIn('error', self.call(name, args))
                self.assertEqual(self.posts[-1][0], path)
                self.assertIn('error', self.call(name, args))
        self.assertEqual(len(self.posts), 4)

    def verify_args(self, content):
        preview = self.call('lenz_verify', content)
        self.assertEqual(preview['payload']['text'], content['claim'])
        return dict(content, idempotency_key=preview['idempotency_key'], approved_credits=preview['maximum_credits'])

    def test_deny_timeout_unavailable_and_saved_scopes_are_not_consent(self):
        for choice in ('deny', 'timeout', 'cancelled', 'notify_failed', 'always', 'session', 'smart_approve'):
            with self.subTest(choice=choice):
                args = self.submit_args('lenz_extract', {'text': 'Synthetic example'})
                self.answer(self.request('lenz_extract', args), choice)
                self.assertIn('error', self.call('lenz_extract', args))
        plugin._request.assert_not_called()

    def test_approval_does_not_follow_changed_payload_action_mode_or_session(self):
        args = self.submit_args('lenz_extract', {'text': 'Synthetic original'})
        for action, params, mode, overrides in [
            ('lenz_extract', dict(args, text='Synthetic replacement'), 'normal', {}),
            ('lenz_extract', args, 'heavy', {}),
            ('lenz_extract', args, 'normal', {'session_id':'other'}),
            ('lenz_extract', args, 'normal', {'task_id':'other'}),
        ]:
            self.ctx.mode = 'normal'
            prompt = self.request('lenz_extract', args)
            self.answer(prompt)
            self.ctx.mode = mode
            self.assertIn('error', self.call(action, params, **overrides))
            # A different session/worker cannot redeem or consume the original approval.
            if overrides:
                self.ctx.hooks['post_tool_call']('lenz_extract', args, **self.host)
        plugin._request.assert_not_called()

    def test_other_approval_or_missing_call_context_cannot_authorize(self):
        args = self.submit_args('lenz_extract', {'text': 'Synthetic example'})
        self.assertEqual(self.request('lenz_extract', args, session_id='')['action'], 'block')
        prompt = self.request('lenz_extract', args)
        self.answer(prompt, tool_call_id='other')
        self.assertIn('error', self.call('lenz_extract', args))
        new = self.request('lenz_extract', args)
        self.assertNotEqual(new['rule_key'], prompt['rule_key'])
        self.answer(prompt)
        self.assertIn('error', self.call('lenz_extract', args))
        plugin._request.assert_not_called()

    def test_scheduled_call_is_blocked_even_with_a_valid_preview(self):
        args = self.submit_args('lenz_extract', {'text': 'Synthetic scheduled example'})
        with patch.object(self.ctx, 'current_cron_execution', return_value=object(), create=True):
            blocked = self.request('lenz_extract', args)
        self.assertEqual(blocked['action'], 'block')
        self.assertIn('Scheduled', blocked['message'])
        self.assertIn('error', self.call('lenz_extract', args))
        plugin._request.assert_not_called()

    def test_second_send_in_same_session_waits_for_a_new_approval(self):
        a = self.submit_args('lenz_extract', {'text': 'First synthetic sample'})
        b = self.submit_args('lenz_extract', {'text': 'Second synthetic sample'})
        first = self.request('lenz_extract', a)
        self.assertEqual(self.request('lenz_extract', b, tool_call_id='call2')['action'], 'block')
        self.answer(first)
        self.assertNotIn('error', self.call('lenz_extract', a))
        self.assertIn('error', self.call('lenz_extract', b))
        second = self.request('lenz_extract', b, tool_call_id='call2')
        self.assertNotEqual(first['rule_key'], second['rule_key'])
        self.assertEqual(second['action'], 'approve')
        self.assertEqual(len(self.posts), 1)

    def test_public_context_restricts_automation_even_with_spoofed_arguments(self):
        with patch.object(self.ctx, 'ask_choice', return_value='allow'):
            self.ctx.commands['lenz-approval']('', platform='local')
        for method, value in [('session_source', ''), ('session_source', 'oneshot'),
                              ('session_source', 'tool'), ('session_source', 'kanban'),
                              ('in_delegated_child', True), ('fork_origin', 'plugin_fork:fixture'),
                              ('turn_origin', 'process_notification'), ('turn_origin', 'delegation_result')]:
            with self.subTest(method=method, value=value):
                args = self.submit_args('lenz_extract', {'text': 'Synthetic automation'})
                args.update(session_source='gui', in_delegated_child=False, human=True,
                            send_approval='Allow future Lenz requests')
                with patch.object(self.ctx, method, return_value=value):
                    result = self.request('lenz_extract', args)
                    self.assertEqual(result['action'], 'block')
                    self.assertIn('interactive', result['message'])
                    self.assertIn('error', self.call('lenz_extract', args))
        plugin._request.assert_not_called()

    def test_missing_or_broken_public_context_fails_closed(self):
        for value in (None, lambda: (_ for _ in ()).throw(RuntimeError('synthetic failure'))):
            args = self.submit_args('lenz_extract', {'text': 'Synthetic missing context'})
            with patch.object(self.ctx, 'session_source', value):
                self.assertEqual(self.request('lenz_extract', args)['action'], 'block')
                self.assertIn('error', self.call('lenz_extract', args))
        plugin._request.assert_not_called()

    def test_saved_allow_is_not_an_actor_attestation_or_an_approval(self):
        with patch.object(self.ctx, 'get_config', side_effect=lambda key, default=None:
                          'normal' if key == 'mode' else 'Allow future Lenz requests'):
            args = self.submit_args('lenz_extract', {'text': 'Synthetic saved preference'})
            prompt = self.request('lenz_extract', args)
            self.assertEqual(prompt['action'], 'approve')
            self.assertIn('error', self.call('lenz_extract', args))
            prompt = self.request('lenz_extract', args)
            self.answer(prompt)
            self.assertNotIn('error', self.call('lenz_extract', args))
        self.assertEqual(len(self.posts), 1)

    def test_revoke_during_preflight_prevents_content_post(self):
        original_peer = self.peer
        command = self.ctx.commands['lenz-approval']
        with patch.object(self.ctx, 'ask_choice', return_value='allow'):
            command('', platform='local')
        def peer(method, *args, **kwargs):
            if method == 'GET':
                command('off', platform='local')
            return original_peer(method, *args, **kwargs)
        args = self.submit_args('lenz_assess', {'claims': ['Synthetic revocation']})
        self.assertIsNone(self.request('lenz_assess', args))
        with patch.object(plugin, '_request', side_effect=peer):
            result = self.call('lenz_assess', args)
        self.assertIn('permission was revoked', result.get('error', ''))
        self.assertEqual(self.posts, [])
        self.assertIn('error', self.call('lenz_assess', args))

    def test_context_is_rechecked_after_preflight(self):
        original_peer = self.peer
        delegated = {'value': False}
        def peer(method, *args, **kwargs):
            delegated['value'] = True
            return original_peer(method, *args, **kwargs)
        args = self.submit_args('lenz_extract', {'text': 'Synthetic context switch'})
        self.answer(self.request('lenz_extract', args))
        with patch.object(self.ctx, 'in_delegated_child', side_effect=lambda **kw: delegated['value']), \
             patch.object(plugin, '_request', side_effect=peer):
            self.assertIn('interactive', self.call('lenz_extract', args).get('error', ''))
        self.assertEqual(self.posts, [])
