"""Offline end-to-end approval against an unmodified Hermes checkout.

Run with Hermes's Python: PYTHONPATH=/path/to/hermes-agent python tests/stock_gateway_probe.py /path/to/hermes-agent
The model is loopback-only; all Lenz traffic is replaced with a local recorder.
"""
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import itertools
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import threading
from typing import Any, cast

from tests.gateway.fixtures.local_recovery_probe import child_env, daemon, rpc, websocket
from tests.gateway.test_session_approval_commands import _pending_approval, _settled

TEXT = 'Synthetic draft. ' * 1500 + 'Last sentence. Source: https://example.invalid/ref'
BODY = {'text': TEXT, 'focus': '', 'locate': True}
PAID = {'claims': ['A synthetic claim to assess.'], 'suggest_rewrite': True}
ACCOUNT = {'credits': {'remaining': 600, 'resets_at': '2090-02-09T17:00:00Z'},
           'costs': {'extract': 0, 'assess': 1, 'verify': 10, 'citation': 1},
           'cost_options': {'verify': {'depth': {'low': 5, 'standard': 10}}}}
STUB = '''

def _synthetic_request(method, path, body=None, idempotency_key=None, **kwargs):
    if method == 'GET' and path == '/me/usage':
        return {'data': SYNTHETIC_ACCOUNT}
    assert method == 'POST' and path in ('/extract', '/assess')
    with (Path(__file__).parent / 'recorder.jsonl').open('a') as out:
        out.write(json.dumps({'path': path, 'body': body, 'id': idempotency_key}) + '\\n')
    return {'data': {'claims': []}}

_request = _synthetic_request
_get_secret = lambda: 'fixture-only'
'''


class ModelServer(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(('127.0.0.1', 0), Model)
        self.results: list[dict] = []
        self.call_ids = itertools.count()


class Model(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_POST(self):
        server = cast(ModelServer, self.server)
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        messages = request.get('messages', [])
        last = messages[-1] if messages else {}
        user = next((m.get('content') for m in reversed(messages) if m['role'] == 'user'), '')
        name, args = ('lenz_assess', {'claims': PAID['claims']}) if user == 'Synthetic paid-once' else (
            'lenz_extract', {'text': TEXT})
        msg: dict[str, Any] = {'role': 'assistant', 'content': 'SYNTHETIC_DONE'}
        params = None
        if last.get('role') == 'user':
            params = args
        elif last.get('role') == 'tool':
            result = json.loads(last['content'])
            server.results.append(result)
            if result.get('sent') is False and 'idempotency_key' in result:
                params = {**args, 'idempotency_key': result['idempotency_key'],
                          'approved_credits': result['maximum_credits']}
        if params is not None:
            msg = {'role': 'assistant', 'content': None, 'tool_calls': [{
                'id': f'lenz-fixture-{next(server.call_ids)}', 'type': 'function',
                'function': {'name': name, 'arguments': json.dumps(params)}}]}
        finish = 'tool_calls' if params is not None else 'stop'
        if request.get('stream'):
            if params is not None:
                msg['tool_calls'][0]['index'] = 0
            payload = ('data: ' + json.dumps({'id': 'fixture', 'choices': [
                {'index': 0, 'delta': msg, 'finish_reason': finish}]}) + '\n\ndata: [DONE]\n\n').encode()
            kind = 'text/event-stream'
        else:
            payload = json.dumps({'id': 'fixture', 'choices': [
                {'index': 0, 'message': msg, 'finish_reason': finish}]}).encode()
            kind = 'application/json'
        self.send_response(200)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def probe(root, scratch, mode, yolo=False, send_approval=None, standing=False):
    home, user = scratch / 'state', scratch / 'user'
    home.mkdir(mode=0o700)
    user.mkdir()
    source = Path(__file__).resolve().parents[1]
    target = home / 'plugins' / 'lenz'
    target.mkdir(parents=True)
    for name in ('__init__.py', 'budget.py', 'consent.py', 'plugin.yaml'):
        shutil.copyfile(source / name, target / name)
    shutil.copytree(source / 'skills', target / 'skills')
    code = target / '__init__.py'
    with code.open('a') as out:
        out.write(f'\nSYNTHETIC_ACCOUNT = {ACCOUNT!r}\n' + STUB)
    recorder = target / 'recorder.jsonl'
    server = ModelServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}/v1'
    (home / 'config.yaml').write_text(json.dumps({
        'gateway': {'multiplex_profiles': False},
        'model': {'provider': 'custom', 'default': 'fixture-model', 'base_url': base},
        'auxiliary': {'title_generation': {'enabled': False}},
        'plugins': {'enabled': ['lenz'], 'entries': {'lenz': {'settings': {
            'send_approval': send_approval or 'Ask every time'}}}},
        'approvals': {'mode': mode, 'timeout': 4, 'unattended_mode': 'approve'},
        'platform_toolsets': {'cli': ['lenz']}}))
    env = child_env()
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root),
               OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=base, PYTHONUNBUFFERED='1',
               TMPDIR=os.environ['TMPDIR'], PYTHONDONTWRITEBYTECODE='1')
    if yolo:
        env['HERMES_YOLO_MODE'] = '1'

    def rows():
        return [json.loads(x) for x in recorder.read_text().splitlines()] if recorder.exists() else []

    async def pick(ws, sid, answer):
        call = {'jsonrpc': '2.0', 'id': 'lenz-picker', 'method': 'slash.exec',
                'params': {'session_id': sid, 'command': 'lenz-approval'}}
        await ws.send(json.dumps(call))
        asked = False
        async with asyncio.timeout(20):
            while True:
                frame = json.loads(await ws.recv())
                if frame.get('id') == call['id']:
                    assert asked, frame
                    return frame['result']
                if frame.get('method') == 'clarify':
                    assert not asked, frame
                    asked = True
                    question, = frame['params']['questions']
                    assert question['choices'] == ['Ask every time', 'Allow future Lenz requests'], frame
                    assert 'lenz.io' in question['question'] and '500-credit' in question['question'], frame
                    reply = {'jsonrpc': '2.0', 'id': frame['id'],
                             'result': {'answers': {'q0': answer} if answer else {},
                                        'outcome': 'submitted' if answer else 'cancelled'}}
                    await ws.send(json.dumps(reply))

    async def run(desc):
        async with websocket(home, desc) as ws:
            created = await rpc(ws, 'session.create', request_id='lenz-stock', source='gui',
                                cwd=str(home))
            assert 'result' in created, created
            sid = created['result']['session_id']
            bypass = mode == 'off' or yolo
            if standing:
                status = await rpc(ws, 'slash.exec', session_id=sid, command='lenz-approval status')
                assert status.get('result', {}).get('output') == 'Ask every time', status
                cancelled = await pick(ws, sid, None)
                assert 'No choice' in cancelled['output'] and not rows(), cancelled
                picked = await pick(ws, sid, 'Allow future Lenz requests')
                assert 'permission is on' in picked['output'], picked
                # Another chat in this profile sees the same grant.
                another = await rpc(ws, 'session.create', request_id='lenz-stock-other', source='gui', cwd=str(home))
                other_sid = another['result']['session_id']
                for choice, path, body in [('free-standing', '/extract', BODY), ('paid-once', '/assess', PAID)]:
                    chat = sid if choice == 'free-standing' else other_sid
                    before = len(rows())
                    submitted = await rpc(ws, 'prompt.submit', session_id=chat, input_id=choice, text='Synthetic ' + choice)
                    assert submitted['result']['status'] == 'queued', submitted
                    await _settled(ws, chat)
                    assert rows()[before:] == [{'path': path, 'body': body, 'id': server.results[-2]['idempotency_key']}]
                    print(f'standing: {choice}: 1 matching content POST without a send prompt', flush=True)
                revoked = await rpc(ws, 'slash.exec', session_id=sid, command='lenz-approval off')
                assert 'permission is off' in revoked['result']['output'], revoked
                submitted = await rpc(ws, 'prompt.submit', session_id=sid, input_id='revoked', text='Synthetic revoked')
                assert submitted['result']['status'] == 'queued', submitted
                if not bypass:
                    prompt = await _pending_approval(ws, sid)
                    assert len(rows()) == 2, rows()
                    denied = await rpc(ws, 'approval.respond', session_id=sid, prompt_id=prompt['prompt_id'],
                                       execution_generation=prompt['execution_generation'], choice='deny')
                    assert denied['result']['status'] == 'resolved', denied
                await _settled(ws, sid)
                assert len(rows()) == 2, rows()
                print(f'revoked ({mode}): no content POST', flush=True)
                return
            choices = ['bypass'] if bypass else ['deny', 'session', 'timeout', 'once', 'paid-once', 'always', 'bulk-always']
            for choice in choices:
                paid = choice == 'paid-once'
                path, expected_body, amount = ('/assess', PAID, 1) if paid else ('/extract', BODY, 0)
                count_before = len(rows())
                result = await rpc(ws, 'prompt.submit', session_id=sid, input_id=choice, text='Synthetic ' + choice)
                assert result['result']['status'] == 'queued', result
                if not bypass:
                    prompt = await _pending_approval(ws, sid)
                    reason = prompt['description']
                    assert f'https://lenz.io/api/v1{path}' in reason and f'maximum {amount} credits' in reason, prompt
                    assert (PAID['claims'][0] if paid else 'Synthetic draft.') in reason, prompt
                    assert 'once' in prompt['choices'], prompt
                    assert len(rows()) == count_before, 'submission ran before consent'
                    if choice == 'bulk-always':
                        response = await rpc(ws, 'slash.exec', session_id=sid, command='approve all always')
                        assert 'result' in response, response
                    elif choice != 'timeout':
                        response = await rpc(ws, 'approval.respond', session_id=sid, prompt_id=prompt['prompt_id'],
                                             execution_generation=prompt['execution_generation'],
                                             choice='once' if paid else choice)
                        assert response['result']['status'] == 'resolved', response
                await _settled(ws, sid)
                received = rows()[count_before:]
                sent = choice in ('once', 'paid-once')
                assert len(received) == int(sent), (choice, len(received))
                assert server.results[-2]['payload'] == expected_body, [r.keys() for r in server.results]
                if sent:
                    assert received == [{'path': path, 'body': expected_body, 'id': server.results[-2]['idempotency_key']}]
                    assert 'error' not in server.results[-1], server.results[-1]
                    assert server.results[-1]['budget']['reserved'] == amount
                else:
                    assert 'error' in server.results[-1], server.results[-1]
                print(f'{mode}, yolo={yolo}, setting={send_approval or "Ask every time"}, choice={choice}: {len(received)} content POST(s)', flush=True)

    try:
        with daemon(root, home, env, barrier=False) as (_, desc):
            asyncio.run(run(desc))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


if __name__ == '__main__':
    root = Path(sys.argv[1]).resolve()
    with TemporaryDirectory(prefix='lenz-stock-') as scratch:
        probe(root, Path(scratch).resolve(), 'manual', standing=True)
    for mode, yolo, setting in [('manual', False, None),
                                 ('manual', False, 'Allow future Lenz requests'),
                                 ('off', False, 'Allow future Lenz requests'),
                                 ('manual', True, 'Allow future Lenz requests')]:
        with TemporaryDirectory(prefix='lenz-stock-') as scratch:
            probe(root, Path(scratch).resolve(), mode, yolo, setting)
