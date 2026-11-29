"""Bind Hermes' stock approve-once decision to a single unchanged Lenz send."""
import json
import time
import uuid
from threading import Lock

_CONTENT_TOOLS = {'lenz_' + action: action for action in ('extract', 'assess', 'verify', 'review')}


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

    @staticmethod
    def _call(host):
        return tuple(host.get(k) for k in ('session_id', 'turn_id', 'tool_call_id'))

    def before_tool(self, tool_name, args, **host):
        action = _CONTENT_TOOLS.get(tool_name)
        if action is None or 'approved_credits' not in args:
            return None
        try:
            current_cron = getattr(self.ctx, 'current_cron_execution', None)
            if current_cron is not None and current_cron() is not None:
                raise ValueError('Scheduled Lenz submissions are not supported. Nothing sent.')
            call = self._call(host)
            task_id = host.get('task_id')
            if not all((*call, task_id)):
                raise ValueError('Lenz needs an interactive Hermes tool call for approval. Nothing sent.')
            destination, body, amount, tag = self.describe(action, args)
            key = 'lenz:' + uuid.uuid4().hex
            message = _message(action, destination, body, amount)
            with self.lock:
                now = time.monotonic()
                self.pending = {session: row for session, row in self.pending.items() if row['expires'] > now}
                if call[0] in self.pending or len(self.pending) >= 128:
                    raise ValueError('Another Lenz approval is pending. Finish it before starting another. Nothing sent.')
                # Only the digest is retained; each attempt gets a new host rule key,
                # so an old session/always grant cannot silently cover a later request.
                self.pending[call[0]] = {'call': call, 'task': task_id, 'key': 'plugin_rule:' + key,
                                         'action': action, 'tag': tag, 'expires': now + 900, 'once': False}
            return {'action': 'approve', 'message': message, 'rule_key': key}
        except ValueError as exc:
            return {'action': 'block', 'message': str(exc)}

    def after_approval(self, pattern_key, choice, **host):
        call = self._call(host)
        with self.lock:
            row = self.pending.get(call[0])
            if row is None or row['call'] != call or row['key'] != pattern_key:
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
                if row['once'] and row['expires'] > time.monotonic() and (row['action'], row['tag']) == (action, tag):
                    return
        raise ValueError('Fresh Hermes approval required for this exact request. Choose Approve once. Nothing sent.')
