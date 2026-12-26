"""Check claims and review drafts with Lenz from Hermes Agent."""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

_API = 'https://lenz.io/api/v1'
_VERSION = '2026-10-11'
_SETUP = (
    'Configure LENZ_API_KEY in Settings -> Plugins -> Lenz (or the profile .env) '
    'and start a fresh session. Never paste a key in chat.'
)

_MODES = {
    'light': {
        'max_items': 3,
        'max_review_checks': 5,
        'guidance': 'Tie-breakers and explicitly requested spot-checks only. Check 1-3 disputed claims via lenz_check rather than whole-draft reviews.',
    },
    'critical-only': {
        'max_items': 5,
        'max_review_checks': 10,
        'guidance': 'High-consequence claims, conflicting research ties, or explicit user requests only; skip low-stakes checks.',
    },
    'moderate': {
        'max_items': 8,
        'max_review_checks': 12,
        'guidance': 'Verify disputed facts, concrete figures/dates/versions, and citations where error would mislead. Prefer targeted lenz_check over lenz_review.',
    },
    'normal': {
        'max_items': 15,
        'max_review_checks': 25,
        'guidance': 'Balanced: use lenz_check for specific claims, citations, math, or logic; use lenz_review when shipping a substantive draft.',
    },
    'heavy': {
        'max_items': 20,
        'max_review_checks': 50,
        'guidance': 'Thorough verification for high-stakes deliverables and audits; still prefer targeted lenz_check when only a few claims are at issue.',
    },
}

_TERMINAL_CHECK = {'completed', 'failed', 'cancelled'}
_TERMINAL_REVIEW = {'completed', 'failed', 'cancelled'}
_TERMINAL_VERIFY = {'completed', 'failed', 'cancelled', 'needs_input'}
_ACTIVE = ('queued', 'running', 'processing')
_RUN_RESULTS = ('clean', 'issues_found', 'needs_review', 'incomplete', 'unchecked')
_VERIFIERS = {'fact', 'citation', 'math', 'logic'}
_ITEM_STR_FIELDS = ('url', 'doi', 'cite', 'citation', 'cited_title', 'cited_year', 'cited_journal', 'source_text', 'published_date')


def _mode(ctx) -> tuple[str, dict]:
    raw = str(ctx.get_config('mode', default='normal') or 'normal').strip().lower().replace('_', '-')
    if raw not in _MODES:
        raise ValueError(f"Invalid Lenz mode {raw!r}; choose light, moderate, normal, heavy, or critical-only.")
    return raw, _MODES[raw]


def _text(value, name: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} must be a non-empty string.')
    if len(value) > maximum:
        raise ValueError(f'{name} exceeds {maximum} characters ({len(value)} given).')
    return value.strip()


def _idempotency_key(args: dict) -> str:
    value = args.get('idempotency_key')
    if value is None or value == '':
        return str(uuid.uuid4())
    if not isinstance(value, str):
        raise ValueError('idempotency_key must be a canonical lowercase UUIDv4.')
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        raise ValueError('idempotency_key must be a canonical lowercase UUIDv4.') from None
    if parsed.version != 4 or str(parsed) != value:
        raise ValueError('idempotency_key must be a canonical lowercase UUIDv4.')
    return value


def _wait_budget(args: dict, default: int, ceiling: int) -> int:
    raw = args.get('wait_seconds', default)
    if isinstance(raw, bool) or not isinstance(raw, int) or not (0 <= raw <= ceiling):
        raise ValueError(f'wait_seconds must be an integer between 0 and {ceiling}.')
    return raw


def _boolean(args: dict, name: str, default: bool = False) -> bool:
    value = args.get(name, default)
    if not isinstance(value, bool):
        raise ValueError(f'{name} must be a boolean.')
    return value


def _valid_job_id(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r'[A-Za-z0-9_-]{1,120}', value))


def _get_secret() -> str:
    from agent.secret_scope import get_secret
    return (get_secret('LENZ_API_KEY') or '').strip()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_request(request, timeout: float):
    return urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout)


def _request(method: str, path: str, body: dict | None = None, idempotency_key: str | None = None, *, timeout: float = 95.0) -> dict:
    key = _get_secret()
    if not key:
        raise ValueError('No Lenz key. ' + _SETUP)
    if not key.isascii() or not key.isprintable() or any(c.isspace() for c in key):
        raise ValueError('Malformed Lenz key. ' + _SETUP)
    payload = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(
        _API + path,
        data=payload,
        method=method,
        headers={
            'Authorization': 'Bearer ' + key,
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-Lenz-API-Version': _VERSION,
        },
    )
    if idempotency_key is not None:
        req.add_header('Idempotency-Key', idempotency_key)
    try:
        with _open_request(req, timeout=timeout) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                return {'error': 'Lenz response exceeded 4 MiB. No verdict accepted.', 'verified': False}
            data = json.loads(raw)
            ver = response.headers.get('X-Lenz-API-Version')
            if (not isinstance(data, dict) or (ver and ver != _VERSION)
                    or ('status' in data and not isinstance(data['status'], str))):
                return {'error': 'Unexpected Lenz response contract. No verdict accepted.', 'verified': False}
            return {'http_status': response.status, 'data': data}
    except urllib.error.HTTPError as exc:
        retry_after = None
        if exc.headers:
            ra = exc.headers.get('Retry-After')
            if ra and ra.isdigit():
                retry_after = int(ra)
        try:
            exc.close()
        except Exception:
            pass
        messages = {
            401: 'Lenz API key rejected. ' + _SETUP,
            402: 'Lenz declined this request. Check your account at lenz.io.',
            403: 'Lenz denied access for this key or resource.',
            404: 'Requested Lenz job or resource was not found.',
            409: ('Request may still be running. Wait, then retry the same input with the returned idempotency_key.'
                  if idempotency_key else 'Job state changed. Check the current status before trying again.'),
            422: 'Lenz rejected the request input as uncheckable or malformed.',
            429: 'Lenz rate or concurrency limit reached; wait before retrying.',
            502: 'Lenz step failed deterministically on this input; do not retry unchanged.',
            503: 'Lenz upstream providers are temporarily busy or unavailable; retry shortly.',
        }
        out = {
            'error': messages.get(exc.code, f'Lenz API HTTP {exc.code}.'),
            'http_status': exc.code,
            'retryable': exc.code in (409, 429, 503, 504),
            'verified': False,
        }
        if retry_after is not None:
            out['retry_after_seconds'] = retry_after
        if idempotency_key is not None:
            out['idempotency_key'] = idempotency_key
        return out
    except (urllib.error.URLError, TimeoutError, OSError):
        out = {
            'error': ('Lenz API timed out or was unreachable. Retry the same input with the returned idempotency_key.'
                      if idempotency_key else 'Lenz API timed out or was unreachable.'),
            'retryable': True,
            'verified': False,
        }
        if idempotency_key is not None:
            out['idempotency_key'] = idempotency_key
        return out
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {'error': 'Lenz returned invalid JSON; no verdict accepted.', 'retryable': False, 'verified': False}


def _sleep_poll(seconds: float) -> None:
    time.sleep(seconds)


def _poll_until_done(poll_path: str, initial: dict, terminal: set[str], wait_seconds: int) -> dict:
    if 'error' in initial or wait_seconds <= 0:
        return initial
    data = initial.get('data') or {}
    if data.get('status') in terminal or data.get('status') not in _ACTIVE:
        return initial
    deadline = time.monotonic() + wait_seconds
    current = initial
    while time.monotonic() < deadline:
        hint = (current.get('data') or {}).get('poll_after_seconds')
        delay = float(hint) if isinstance(hint, (int, float)) and hint > 0 else 3.0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        _sleep_poll(min(max(delay, 1.5), 8.0, remaining))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        polled = _request('GET', poll_path, timeout=min(45.0, remaining))
        if 'error' in polled:
            return polled
        current = polled
        status = (current.get('data') or {}).get('status')
        if status in terminal or status not in _ACTIVE:
            return current
    return current


def _compact_finding(f: dict) -> dict:
    out = {
        'index': f.get('index'),
        'verifier': f.get('verifier'),
        'status': f.get('status'),
        'is_issue': f.get('is_issue'),
        'verdict': f.get('verdict'),
    }
    for key in ('confidence', 'triage', 'item_id'):
        if f.get(key) is not None:
            out[key] = f[key]
    if f.get('statement'):
        out['statement'] = f['statement']
    if f.get('rationale'):
        out['rationale'] = f['rationale']
    sugg = f.get('suggestion')
    if isinstance(sugg, dict):
        if sugg.get('rewrite'):
            out['rewrite'] = sugg['rewrite']
        if sugg.get('edits'):
            out['edits'] = sugg['edits']
    fact = f.get('fact')
    if isinstance(fact, dict):
        sources = fact.get('sources') or []
        if isinstance(sources, list):
            out['sources'] = [
                {k: s[k] for k in ('title', 'url', 'source_name') if s.get(k)}
                for s in sources[:5] if isinstance(s, dict)
            ]
        if fact.get('url'):
            out['report_url'] = fact['url']
        cov = fact.get('coverage')
        if isinstance(cov, dict) and cov.get('status'):
            out['coverage'] = cov['status']
    cit = f.get('citation')
    if isinstance(cit, dict):
        c_out = {}
        if isinstance(cit.get('source'), dict) and cit['source'].get('url'):
            c_out['source_url'] = cit['source']['url']
        for k in ('reason', 'snippet', 'missing_quote', 'hint'):
            if cit.get(k):
                c_out[k] = cit[k]
        if c_out:
            out['citation'] = c_out
    fail = f.get('failure')
    if isinstance(fail, dict):
        out['failure'] = {k: fail[k] for k in ('code', 'detail', 'retryable', 'hint') if fail.get(k) is not None}
    return out


def _format_response(resp: dict, detail: str, *, idempotency_key: str | None = None,
                     job_kind: str | None = None, job_id: str | None = None) -> dict:
    """Keep the caller's job identity on errors and in both response formats."""
    data = resp.get('data') or {}
    field = 'task_id' if job_kind == 'verification' else f'{job_kind}_id'
    if job_id and data.get(field, job_id) != job_id:
        resp = {'error': 'Lenz returned a different job identifier. No verdict accepted.', 'verified': False}
    if job_kind and 'error' not in resp:
        terminal = _TERMINAL_VERIFY if job_kind == 'verification' else _TERMINAL_CHECK
        status = data.get('status')
        if status not in _ACTIVE and status not in terminal:
            resp = {'error': 'Unexpected Lenz job status. No verdict accepted.', 'verified': False}
        elif status == 'completed' and job_kind in ('check', 'review'):
            verdict = data.get('result') if data.get('result') is not None else data.get('outcome')
            if verdict not in _RUN_RESULTS:
                resp = {'error': 'Incomplete Lenz result. No verdict accepted.', 'verified': False}
    if 'error' in resp:
        out = dict(resp)
    elif detail == 'full':
        out = dict(data)
    else:
        out = _compact_response(data)
    if job_kind and _valid_job_id(job_id):
        out[field] = job_id
        can_resume = resp.get('retryable') is True if 'error' in resp else data.get('status') in _ACTIVE
        if can_resume:
            if 'error' not in resp and data.get('poll_after_seconds') is not None:
                out['poll_after_seconds'] = data['poll_after_seconds']
            out['next'] = {'tool': 'lenz_status', 'kind': job_kind, 'id': job_id}
    if idempotency_key:
        out['idempotency_key'] = idempotency_key
    return out


def _compact_response(data: dict) -> dict:
    out: dict = {}
    for id_key in ('check_id', 'review_id', 'task_id'):
        if data.get(id_key):
            out[id_key] = data[id_key]
    for k in ('status', 'outcome', 'verifier', 'language', 'reason', 'hint', 'warnings'):
        if data.get(k) is not None:
            out[k] = data[k]
    credits = data.get('credits')
    if isinstance(credits, dict) and 'charged' in credits:
        out['charged'] = credits['charged']
    findings = data.get('findings')
    if isinstance(findings, list):
        out['issues_count'] = sum(1 for f in findings if isinstance(f, dict) and f.get('is_issue'))
        out['findings'] = [_compact_finding(f) for f in findings if isinstance(f, dict)]
    if isinstance(data.get('suggestion'), dict) and data['suggestion'].get('rewrite'):
        out['document_rewrite'] = data['suggestion']['rewrite']
    unchecked = data.get('unchecked')
    if isinstance(unchecked, list) and unchecked:
        out['unchecked_count'] = len(unchecked)
        out['unchecked_sample'] = unchecked[:8]
    if isinstance(data.get('result'), str):
        out['result'] = data['result']
    elif isinstance(data.get('result'), dict):
        # Legacy /verify/status completed payload
        r = data['result']
        out['result'] = {k: r.get(k) for k in ('claim', 'verdict', 'lenz_score', 'confidence', 'key_finding', 'suggested_rewrite') if r.get(k) is not None}
        if isinstance(r.get('sources'), list):
            out['result']['sources'] = [{k: s[k] for k in ('title', 'url') if s.get(k)} for s in r['sources'][:5] if isinstance(s, dict)]
    if data.get('failure'):
        f = data['failure']
        out['failure'] = {k: f[k] for k in ('code', 'detail', 'retryable', 'hint') if isinstance(f, dict) and f.get(k) is not None}
    return out


def _submission_result(res: dict, kind: str, key: str, wait: int, detail: str) -> dict:
    if 'error' in res:
        return {**res, 'idempotency_key': key}
    field = f'{kind}_id'
    job = res['data'].get(field)
    if not _valid_job_id(job):
        return {'error': f'Lenz {kind} submission did not return a valid {field}.',
                'verified': False, 'idempotency_key': key}
    if wait > 0 and (kind == 'review' or res.get('http_status') == 202):
        terminal = _TERMINAL_REVIEW if kind == 'review' else _TERMINAL_CHECK
        res = _poll_until_done(f'/{kind}s/{job}', res, terminal, wait)
    return _format_response(res, detail, idempotency_key=key, job_kind=kind, job_id=job)


def _extraction_result(data: dict, key: str, locate: bool, detail: str) -> dict:
    """Distinguish an explicit empty result from an incomplete response."""
    invalid = {'error': 'Incomplete Lenz extraction response. No statements accepted.',
               'verified': False, 'idempotency_key': key}
    status = data.get('status', 'ready')
    if status not in ('ready', 'no_checkable_claim', 'no_match'):
        return invalid
    # Older responses used claims[].claim instead of statements[].statement.
    field = 'statement' if 'statements' in data else 'claim'
    rows = data.get(field + 's', [])
    if not isinstance(rows, list) or (status == 'ready') != bool(rows):
        return invalid
    statements = []
    for row in rows:
        text = row.get(field) if isinstance(row, dict) else row
        if not isinstance(text, str) or not text.strip():
            return invalid
        positions = row.get('positions') if isinstance(row, dict) else None
        if locate and positions:
            statements.append({'statement': text, 'positions': positions})
        else:
            statements.append(text)
    if detail == 'full':
        return {**data, 'idempotency_key': key}
    return {
        'status': status,
        'language': data.get('language'),
        'count': len(statements),
        'statements': statements,
        'idempotency_key': key,
    }


def _build_check_items(args: dict, max_items: int, mode_name: str, verifier: str) -> list[dict]:
    items_out: list[dict] = []
    statements = args.get('statements')
    if statements is not None:
        if not isinstance(statements, list):
            raise ValueError('statements must be a list of strings.')
        for s in statements:
            items_out.append({'statement': _text(s, 'statement', 2000)})
    raw_items = args.get('items')
    if raw_items is not None:
        if not isinstance(raw_items, list):
            raise ValueError('items must be a list of item objects.')
        ctx_limit = 1000 if verifier == 'fact' else 10000
        for raw in raw_items:
            if isinstance(raw, str):
                items_out.append({'statement': _text(raw, 'statement', 2000)})
                continue
            if not isinstance(raw, dict):
                raise ValueError('Each entry in items must be an object or string.')
            item: dict = {}
            if raw.get('statement'):
                item['statement'] = _text(raw['statement'], 'statement', 2000)
            if raw.get('review_index') is not None:
                if not args.get('review_id'):
                    raise ValueError('review_index requires review_id.')
                idx = raw['review_index']
                if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
                    raise ValueError('review_index must be a non-negative integer.')
                item['review_index'] = idx
            if not item.get('statement') and 'review_index' not in item:
                raise ValueError('Each check item requires statement (or review_index with review_id).')
            if raw.get('context'):
                item['context'] = _text(raw['context'], 'item.context', ctx_limit)
            for k in _ITEM_STR_FIELDS:
                if raw.get(k):
                    item[k] = _text(raw[k], f'item.{k}', 4000)
            if raw.get('quotes'):
                if not isinstance(raw['quotes'], list) or len(raw['quotes']) > 3:
                    raise ValueError('item.quotes must be a list of at most 3 strings.')
                item['quotes'] = [_text(q, 'quote', 1000) for q in raw['quotes']]
            if raw.get('cited_authors'):
                if not isinstance(raw['cited_authors'], list):
                    raise ValueError('item.cited_authors must be a list of strings.')
                item['cited_authors'] = [_text(a, 'author', 200) for a in raw['cited_authors'][:20]]
            items_out.append(item)
    if not items_out:
        raise ValueError('Provide statements (list of claims) or items (list of structured check items).')
    if len(items_out) > max_items:
        raise ValueError(
            f"Mode '{mode_name}' allows up to {max_items} item(s) per lenz_check call ({len(items_out)} given). "
            f"Select only the disputed or high-consequence statements."
        )
    return items_out


def _run(ctx, action: str, args: dict) -> dict:
    if not isinstance(args, dict):
        raise ValueError('Tool arguments must be an object.')
    mode_name, policy = _mode(ctx)
    detail = str(args.get('detail', 'compact') or 'compact').strip().lower()
    if detail not in ('compact', 'full'):
        raise ValueError("detail must be 'compact' or 'full'.")

    if action == 'usage':
        res = _request('GET', '/me/usage', timeout=30.0)
        if 'error' in res:
            return res
        d = res['data']
        return {
            'mode': mode_name,
            'mode_limits': {'max_items_per_check': policy['max_items'], 'max_checks_per_review': policy['max_review_checks']},
            'guidance': policy['guidance'],
            'plan': d.get('plan_label') or d.get('plan'),
            'credits': d.get('credits'),
            'costs': d.get('costs'),
            'extract': d.get('extract'),
        }

    if action == 'check':
        verifier = str(args.get('verifier', 'fact') or 'fact').strip().lower()
        if verifier not in _VERIFIERS:
            raise ValueError(f'verifier must be one of {sorted(_VERIFIERS)}.')
        items = _build_check_items(args, policy['max_items'], mode_name, verifier)
        rid = _idempotency_key(args)
        wait_s = _wait_budget(args, default=90, ceiling=180)
        body: dict = {
            'verifier': verifier,
            'items': items,
            'suggest_rewrite': _boolean(args, 'suggest_rewrite', True),
            'visibility': 'private',
            'webhook_url': '',
        }
        if verifier in ('fact', 'math', 'logic'):
            body['wait'] = wait_s > 0
        if args.get('context'):
            ctx_limit = 1000 if verifier == 'fact' else 10000
            body['context'] = _text(args['context'], 'context', ctx_limit)
        if args.get('exclude_sources'):
            ex = args['exclude_sources']
            if not isinstance(ex, list) or len(ex) > 20:
                raise ValueError('exclude_sources must be a list of up to 20 URLs, DOIs, or domains.')
            body['exclude_sources'] = [_text(u, 'exclude_source', 500) for u in ex]
        if args.get('language'):
            body['language'] = _text(args['language'], 'language', 16)
        if args.get('review_id'):
            body['review_id'] = _text(args['review_id'], 'review_id', 64)

        res = _request('POST', '/check', body, idempotency_key=rid, timeout=max(35.0, min(float(wait_s) + 15.0, 110.0)))
        return _submission_result(res, 'check', rid, wait_s, detail)

    if action == 'review':
        text = _text(args.get('text'), 'text', 150000)
        cap = policy['max_review_checks']
        max_checks = args.get('max_checks', cap)
        if isinstance(max_checks, bool) or not isinstance(max_checks, int) or not (1 <= max_checks <= cap):
            raise ValueError(
                f"max_checks in '{mode_name}' mode must be an integer between 1 and {cap} ({max_checks!r} given)."
            )
        rid = _idempotency_key(args)
        wait_s = _wait_budget(args, default=120, ceiling=240)
        body = {
            'text': text,
            'max_checks': max_checks,
            'suggest_edits': _boolean(args, 'suggest_edits'),
            'visibility': 'private',
            'webhook_url': '',
        }
        if args.get('language'):
            body['language'] = _text(args['language'], 'language', 16)
        res = _request('POST', '/review', body, idempotency_key=rid, timeout=60.0)
        return _submission_result(res, 'review', rid, wait_s, detail)

    if action == 'extract':
        text = _text(args.get('text'), 'text', 50000)
        focus = args.get('focus', '') or ''
        if not isinstance(focus, str) or len(focus) > 300:
            raise ValueError('focus must be at most 300 characters.')
        locate = _boolean(args, 'locate')
        rid = _idempotency_key(args)
        body = {'text': text, 'focus': focus, 'locate': locate}
        if args.get('language'):
            body['language'] = _text(args['language'], 'language', 16)
        res = _request('POST', '/extract', body, idempotency_key=rid, timeout=60.0)
        if 'error' in res:
            return {**res, 'idempotency_key': rid}
        return _extraction_result(res.get('data') or {}, rid, locate, detail)

    if action == 'status':
        kind = str(args.get('kind', '')).strip().lower()
        job = _text(args.get('id'), 'id', 120)
        if not _valid_job_id(job):
            raise ValueError('Invalid job id.')
        cancel = _boolean(args, 'cancel')
        if kind == 'check':
            path = f'/checks/{job}/cancel' if cancel else f'/checks/{job}'
            term = _TERMINAL_CHECK
        elif kind == 'review':
            path = f'/reviews/{job}/cancel' if cancel else f'/reviews/{job}'
            term = _TERMINAL_REVIEW
        elif kind == 'verification':
            path = f'/verify/{job}/cancel' if cancel else f'/verify/status/{job}'
            term = _TERMINAL_VERIFY
        else:
            raise ValueError("kind must be 'check', 'review', or 'verification'.")
        if cancel:
            res = _request('POST', path, {}, timeout=30.0)
            return _format_response(res, detail, job_kind=kind, job_id=job)
        wait_s = _wait_budget(args, default=60, ceiling=240)
        res = _request('GET', path, timeout=45.0)
        if wait_s > 0:
            res = _poll_until_done(path, res, term, wait_s)
        return _format_response(res, detail, job_kind=kind, job_id=job)

    raise ValueError(f'Unknown Lenz action {action!r}.')


def register(ctx):
    ctx.register_skill(
        'verification',
        Path(__file__).parent / 'skills' / 'verification' / 'SKILL.md',
        description='Verify disputed claims, citations, math, logic, or drafts with Lenz.',
    )

    detail_prop = {'type': 'string', 'enum': ['compact', 'full'], 'description': "Output verbosity ('compact' default saves tokens; 'full' returns raw API JSON)."}
    idem_prop = {'type': 'string', 'description': 'Optional lowercase UUIDv4 Idempotency-Key (reuse on timeout retry to avoid duplicate checks).'}

    defs = {
        'check': (
            'Verify claims or citations with Lenz. Prefer review for math and logic. Waits for completion by default.',
            {
                'statements': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Statements to check (use for fact, math, or logic).'},
                'items': {'type': 'array', 'items': {'type': 'object'}, 'description': 'Structured items (e.g. {statement, url/doi/cite, quotes, context} for citation checks).'},
                'verifier': {'type': 'string', 'enum': ['fact', 'citation', 'math', 'logic'], 'description': "Verifier to run (default 'fact')."},
                'context': {'type': 'string', 'description': 'Brief entity/scope disambiguation (fact <=1000 chars; math/logic <=10000 chars).'},
                'exclude_sources': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Domains, URLs, or DOIs to exclude from search evidence (prevents circular citation).'},
                'suggest_rewrite': {'type': 'boolean', 'description': 'Include corrected statement rewrite on issues (default true).'},
                'language': {'type': 'string', 'description': "ISO language code or 'auto'."},
                'review_id': {'type': 'string', 'description': 'Parent review_id when checking overflow unchecked[] items.'},
                'wait_seconds': {'type': 'integer', 'minimum': 0, 'maximum': 180, 'description': 'Seconds to wait in-call before returning check_id (default 90).'},
                'detail': detail_prop,
                'idempotency_key': idem_prop,
            },
            [],
        ),
        'review': (
            'Review a draft or public URL with Lenz for factual, citation, math, visual, logic and reference issues.',
            {
                'text': {'type': 'string', 'description': 'Draft text (<=150k chars) or a single public http(s) URL (page, PDF, Google Doc, YouTube, image/audio).'},
                'max_checks': {'type': 'integer', 'minimum': 1, 'maximum': 50, 'description': 'Limit the scope of the review. Defaults to the profile mode limit.'},
                'suggest_edits': {'type': 'boolean', 'description': 'Compute minimal span edits on the draft (default false; issue rewrites still return).'},
                'language': {'type': 'string', 'description': "ISO language code or 'auto'."},
                'wait_seconds': {'type': 'integer', 'minimum': 0, 'maximum': 240, 'description': 'Seconds to wait in-call for completion (default 120).'},
                'detail': detail_prop,
                'idempotency_key': idem_prop,
            },
            ['text'],
        ),
        'extract': (
            'Extract checkable statements (most check-worthy first) from text or a public URL before choosing which ones warrant lenz_check.',
            {
                'text': {'type': 'string', 'description': 'Text (<=50k chars) or a single public URL.'},
                'focus': {'type': 'string', 'description': 'Optional topic filter (<=300 chars) to keep only matching statements.'},
                'locate': {'type': 'boolean', 'description': 'Include character span positions (default false).'},
                'language': {'type': 'string', 'description': "ISO language code or 'auto'."},
                'detail': detail_prop,
                'idempotency_key': idem_prop,
            },
            ['text'],
        ),
        'status': (
            'Poll (auto-waits up to wait_seconds) or cancel an async Lenz check, review, or verification.',
            {
                'kind': {'type': 'string', 'enum': ['check', 'review', 'verification']},
                'id': {'type': 'string'},
                'cancel': {'type': 'boolean', 'description': 'Set true to cancel an in-flight run.'},
                'wait_seconds': {'type': 'integer', 'minimum': 0, 'maximum': 240, 'description': 'Seconds to wait for terminal status (default 60).'},
                'detail': detail_prop,
            },
            ['kind', 'id'],
        ),
        'usage': (
            'Read the connected Lenz account details and the active profile’s verification settings. Sends no document content.',
            {},
            [],
        ),
    }

    for action, (description, properties, required) in defs.items():
        name = 'lenz_' + action
        schema = {
            'name': name,
            'description': description,
            'parameters': {
                'type': 'object',
                'properties': properties,
                'required': required,
                'additionalProperties': False,
            },
        }

        def handler(params, _action=action, **kwargs):
            try:
                return json.dumps(_run(ctx, _action, params or {}), ensure_ascii=False)
            except ValueError as exc:
                return json.dumps({'error': str(exc), 'verified': False})
            except Exception:
                return json.dumps({'error': 'Lenz request failed unexpectedly; no verdict accepted.', 'verified': False})

        ctx.register_tool(name=name, toolset='lenz', schema=schema, handler=handler)
