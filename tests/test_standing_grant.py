"""One Lenz-specific human choice, separate from bulk tool approvals."""
from unittest.mock import patch

import test_consent
from test_lenz import plugin


def test_standing_grant_is_one_choice_then_multiple_sends():
    fixture = test_consent.Consent()
    fixture.setUp()
    try:
        ctx = fixture.ctx
        command = ctx.commands['lenz-approval']
        args = fixture.submit_args('lenz_extract', {'text': 'Synthetic before choice'})
        assert fixture.request('lenz_extract', args)['action'] == 'approve'
        assert 'error' in fixture.call('lenz_extract', args)
        assert not fixture.posts
        with patch.object(ctx, 'ask_choice', return_value='allow') as picker:
            assert 'on' in command('', platform='local')
            picker.assert_called_once()
        for name, value in [('lenz_extract', {'text': 'Synthetic free'}),
                            ('lenz_assess', {'claims': ['Synthetic paid']})]:
            args = fixture.submit_args(name, value)
            assert 'error' in fixture.call(name, args)  # No host pre-tool dispatch.
            assert fixture.request(name, args) is None  # No per-send Lenz prompt.
            assert 'error' not in fixture.call(name, args)
        assert [row[0] for row in fixture.posts] == ['/extract', '/assess']
        other = test_consent.RegisteredContext()
        plugin.register(other)
        assert other.hooks['pre_tool_call']('lenz_assess', args, **fixture.host)['action'] == 'approve'
        with patch.object(ctx, 'profile_name', 'other'):
            assert command('status', platform='local') == 'Ask every time'
            assert fixture.request('lenz_assess', args)['action'] == 'approve'
            ctx.hooks['post_tool_call']('lenz_assess', args, **fixture.host)
        with patch.object(ctx, 'ask_choice', return_value='ask'):
            assert 'off' in command('', platform='local')
        args = fixture.submit_args('lenz_extract', {'text': 'Synthetic revoked'})
        assert fixture.request('lenz_extract', args)['action'] == 'approve'
        assert 'error' in fixture.call('lenz_extract', args)
        assert len(fixture.posts) == 2
    finally:
        fixture.doCleanups()


def test_arguments_remote_and_cancel_cannot_grant():
    ctx = test_consent.RegisteredContext()
    plugin.register(ctx)
    command = ctx.commands['lenz-approval']
    with patch.object(ctx, 'ask_choice', return_value='allow') as picker:
        command('allow', platform='local')
        command('', platform='telegram')
        picker.assert_not_called()
    with patch.object(ctx, 'ask_choice', return_value=None):
        command('', platform='local')
    assert 'Ask every time' in command('status', platform='local')


def test_older_host_keeps_native_once_without_standing():
    fixture = test_consent.Consent()
    fixture.setUp()
    try:
        with patch.object(fixture.ctx, 'session_source', None):
            fixture.ctx.commands.clear()
            plugin.register(fixture.ctx)
            assert not fixture.ctx.commands
            args = fixture.submit_args('lenz_extract', {'text': 'Synthetic legacy host'})
            fixture.answer(fixture.request('lenz_extract', args))
            assert 'error' not in fixture.call('lenz_extract', args)
            assert len(fixture.posts) == 1
    finally:
        fixture.doCleanups()
