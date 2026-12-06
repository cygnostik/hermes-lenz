# Lenz for Hermes

Give Hermes agents autonomous, token-lean access to [Lenz](https://lenz.io)'s unified verification engine (`fact`, `citation`, `math`, `visual`, and `logic`) — built to break research ties, catch hallucinated dates/numbers/citations, and audit consequential drafts without blocking agent workflows on human popups.

![Lenz for Hermes](docs/media/readme-hero.png)

## Install and connect

```sh
hermes plugins install https://github.com/cygnostik/hermes-lenz
hermes plugins enable lenz
hermes tools enable lenz
```

For a named profile, add `-p NAME`.

1. Generate a key at [Lenz API credentials](https://lenz.io/api-credentials).
2. Save `LENZ_API_KEY` in **Hermes Desktop -> Settings -> Plugins -> Lenz** (or in the profile's `.env`). Never paste keys in chat.
3. Verify connectivity with `lenz_usage` ("Check my Lenz balance and mode").

![Hermes Desktop Lenz settings](docs/media/desktop-settings.png)

## Tools (Unified Lenz API `2026-10-11`)

| Tool | Endpoint | Cost (Lenz checks) | Best use |
| --- | --- | --- | --- |
| `lenz_check` | `POST /check` | 1 per item (0 if cached/error; deep research escalates free) | Default choice: verify 1-20 specific facts, citations (`url`/`doi`/`cite`), math, or logic in one call |
| `lenz_extract` | `POST /extract` | 1 when >=1 statement found (0 if empty/cached) | Pull check-worthy statements (with optional `focus`) from long text or a public URL |
| `lenz_review` | `POST /review` | Up to `max_checks` (clean math/visual/logic cost 0) | Pre-delivery audit of a full draft or public URL across all 5 verifiers |
| `lenz_status` | `GET` / `POST .../cancel` | 0 | Wait in-call on an async `check`/`review`, or `cancel=true` to stop and refund unserved checks |
| `lenz_usage` | `GET /me/usage` | 0 | Live check balance, reset timestamp, unit weights, and active profile posture |

## Verification posture (`mode`)

Instead of local lockfiles or approval gates that stall autonomous coding and research bots, `mode` guides agent judgment and sets sensible per-call ceilings against runaway fanout:

| Mode | Max items (`lenz_check`) | Default `max_checks` (`lenz_review`) | Intended posture |
| --- | ---: | ---: | --- |
| `light` | 3 | 5 | Research tie-breakers and explicitly requested spot-checks |
| `critical-only` | 5 | 10 | High-consequence claims and tie-breakers only |
| `moderate` | 8 | 12 | Key figures, dates, versions, and citations where error misleads |
| `normal` (default) | 15 | 25 | Specific checks during work + full review on external drafts |
| `heavy` | 20 | 50 | Deep audits and high-stakes deliverables |

## Built for agent token efficiency

- **Single-call execution:** No mandatory preview-then-resubmit round-trip; `lenz_check`, `lenz_review`, and `lenz_status` poll inside Python (honoring `poll_after_seconds` up to `wait_seconds`) instead of burning multi-turn LLM polling loops.
- **Compact findings by default:** `detail="compact"` strips null boilerplate and raw trace bloat while preserving verdicts, confidence, `is_issue`, rationale, rewrites, warranty coverage, and top source URLs (`detail="full"` returns raw JSON when needed).
- **Safe retries:** Every write carries an `Idempotency-Key` (echoed on timeout with `retryable=true`), blocks HTTP redirects so credentials never forward off `lenz.io`, and defaults to `visibility="private"` with webhooks disabled.

[License](LICENSE) · [Report an issue](https://github.com/cygnostik/hermes-lenz/issues)
