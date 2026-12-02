"""Bind Lenz sends to a native once decision or a separately confirmed grant."""
import json
import time
import uuid
from threading import Lock

_CONTENT_TOOLS = {'lenz_' + action: action for action in ('extract', 'assess', 'verify', 'review')}
_CONTEXT_METHODS = ('session_source', 'in_delegated_child', 'fork_origin', 'turn_origin')

ASK = 'Ask every time'
ALLOW = 'Allow future Lenz requests'



def _message(action, destination, body, amount):
    if 'claims' in body:
        claims = body['claims']
        summary = f'{len(claims)} claim(s), {sum(map(len, claims))} characters in total; first claim starts'
        sample = claims[0]
    else:
        sample = body['text']
        summary = f'{len(sample)} characters of text'
        if body.get('focus'):
            summary += f', {len(body["focus"])} characters of extraction focus'
        summary += '; text starts'
    excerpt = json.dumps(sample[:80]) + ('…' if len(sample) > 80 else '')
    return (f'Lenz {action}: send to {destination}; maximum {amount} credits. '
            f'Choose Approve once only after reviewing the local preview. {summary}: {excerpt}')


class Consent:
    """No matching decision event means no send, even if Hermes skips the prompt."""

    def __init__(self, ctx, describe):
        self.ctx = ctx
        self.describe = describe
        self.lock = Lock()
        self.pending = {}
        self.grants = {}
        self.choices = {}
        self.interactive_context = all(callable(getattr(ctx, name, None)) for name in _CONTEXT_METHODS)

    def supports_standing(self):
        return self.interactive_context and all(callable(getattr(self.ctx, name, None)) for name in
                                                ('current_cron_execution', 'ask_choice', 'register_command'))

    def _profile(self):
        try:
            name = self.ctx.profile_name
        except Exception:
            return None
        return name if isinstance(name, str) and name else None

    def approval_status(self):
        profile = self._profile()
        with self.lock:
            return ALLOW if profile in self.grants else ASK

    def approval_command(self, raw_args, *, platform=None):
        """Choose using Hermes' separate, targeted picker. Text never grants."""
        if not self.supports_standing():
            return 'This Hermes version does not support Lenz standing permission.'
        if platform not in ('local', 'cli'):
            return 'Open /lenz-approval in your local Hermes session.'
        profile = self._profile()
        if profile is None:
            return 'Lenz could not identify this Hermes profile.'
        arg = raw_args.strip().lower()
        if arg == 'status':
            return self.approval_status()
        if arg == 'off':
            with self.lock:
                self.grants.pop(profile, None)
                self.choices.pop(profile, None)
            return 'Lenz standing permission is off.'
        if arg:
            return 'Use /lenz-approval to choose, or /lenz-approval off to revoke.'
        with self.lock:
            if profile in self.choices:
                return 'A Lenz choice is already open.'
            ticket = self.choices[profile] = object()
        answer = None
        try:
            answer = self.ctx.ask_choice(
                'Lenz send approval: allow this running profile to send drafts and claims to lenz.io '
                'without asking each time? The 500-credit cap still applies.',
                [{'value': 'ask', 'label': ASK}, {'value': 'allow', 'label': ALLOW}],
            )
        finally:
            with self.lock:
                if self.choices.get(profile) is ticket:
                    del self.choices[profile]
                    if answer == 'allow':
                        self.grants[profile] = object()
                        outcome = 'Lenz standing permission is on until revoked or Hermes restarts.'
                    elif answer == 'ask':
                        self.grants.pop(profile, None)
                        outcome = 'Lenz standing permission is off.'
                    else:
                        outcome = 'No choice made.'
                else:
                    outcome = 'Lenz choice was revoked.'
        return outcome

    @staticmethod
    def _call(host):
        return tuple(host.get(k) for k in ('session_id', 'turn_id', 'tool_call_id'))

    def _interactive(self):
        # These public host facts only NARROW eligibility. Launch/client labels
        # are not authentication and never replace the native once decision.
        try:
            current_cron = getattr(self.ctx, 'current_cron_execution', None)
            if current_cron is not None and current_cron() is not None:
                raise ValueError('Scheduled Lenz submissions are not supported. Nothing sent.')
            if not self.interactive_context:
                return  # Older supported Hermes releases only use the native per-send prompt.
            eligible = (self.ctx.session_source() in ('cli', 'tui', 'gui', 'acp')
                        and self.ctx.in_delegated_child(include_subprocesses=True) is False
                        and self.ctx.fork_origin() == ''
                        and self.ctx.turn_origin() is None)
        except ValueError:
            raise
        except Exception:
            eligible = False
        if not eligible:
            raise ValueError('Lenz needs a supported interactive Hermes context; automation, delegated and unknown contexts cannot send. Nothing sent.')

    def before_tool(self, tool_name, args, **host):
        action = _CONTENT_TOOLS.get(tool_name)
        if action is None or 'approved_credits' not in args:
            return None
        try:
            self._interactive()
            call = self._call(host)
            task_id = host.get('task_id')
            if not all((*call, task_id)):
                raise ValueError('Lenz needs an interactive Hermes tool call for approval. Nothing sent.')
            destination, body, amount, tag = self.describe(action, args)
            profile = self._profile()
            with self.lock:
                now = time.monotonic()
                self.pending = {session: row for session, row in self.pending.items() if row['expires'] > now}
                if call[0] in self.pending or len(self.pending) >= 128:
                    raise ValueError('Another Lenz approval is pending. Finish it before starting another. Nothing sent.')
                grant = self.grants.get(profile)
                key = 'lenz:' + uuid.uuid4().hex if grant is None else None
                # Only the digest is retained; each attempt gets a new host rule key,
                # so an old session/always grant cannot silently cover a later request.
                self.pending[call[0]] = {'call': call, 'task': task_id, 'key': 'plugin_rule:' + key if key else None,
                                         'action': action, 'tag': tag, 'expires': now + 900, 'once': False,
                                         'grant': grant, 'profile': profile}
            if key:
                return {'action': 'approve', 'message': _message(action, destination, body, amount), 'rule_key': key}
            # No approval or override directive: other Hermes gates still run.
            return None
        except ValueError as exc:
            return {'action': 'block', 'message': str(exc)}

    def after_approval(self, pattern_key, choice, **host):
        call = self._call(host)
        with self.lock:
            row = self.pending.get(call[0])
            if row is None or row['key'] is None or row['call'] != call or row['key'] != pattern_key:
                return
            if choice == 'once' and not (host.get('coalesced') or host.get('decided_by') or host.get('cancelled')):
                row['once'] = True
            else:
                del self.pending[call[0]]

    def after_tool(self, tool_name, args, **host):
        if tool_name in _CONTENT_TOOLS and 'approved_credits' in args:
            call = self._call(host)
            with self.lock:
                row = self.pending.get(call[0])
                if row is not None and row['call'] == call and row['task'] == host.get('task_id'):
                    del self.pending[call[0]]

    def consume(self, action, tag, *, session_id=None, task_id=None):
        with self.lock:
            row = self.pending.get(session_id)
            if row is not None and row['task'] == task_id:
                del self.pending[session_id]
                if (row['action'], row['tag']) != (action, tag):
                    row = None
            else:
                row = None
        if row is not None and (row['once'] or row['grant'] is not None):
            def recheck():
                self._interactive()
                if row['expires'] <= time.monotonic():
                    raise ValueError('Lenz approval expired. Nothing sent.')
                if row['grant'] is not None:
                    profile = self._profile()
                    with self.lock:
                        if profile != row['profile'] or row['grant'] is not self.grants.get(profile):
                            raise ValueError('Lenz standing permission was revoked. Nothing sent.')
            recheck()
            return recheck
        raise ValueError('Fresh Hermes approval required for this exact request. Choose Approve once. Nothing sent.')
