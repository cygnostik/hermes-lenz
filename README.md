# Lenz for Hermes

Check a claim against its source, extract the statements worth verifying, or review a whole draft with [Lenz](https://lenz.io). Hermes returns the findings and links to the evidence.

![Lenz for Hermes](docs/media/catalog-banner.webp)

## Install and connect

```sh
hermes plugins install https://github.com/cygnostik/hermes-lenz
hermes plugins enable lenz
hermes tools enable lenz
```

For a named profile, add `-p NAME`.

1. Create a key in [Lenz API credentials](https://lenz.io/api-credentials).
2. Save `LENZ_API_KEY` in **Hermes Desktop → Settings → Plugins → Lenz** or the profile's `.env`. Never paste a key in chat.
3. Start a new session and ask Hermes to check a public claim.

![Hermes Desktop Lenz settings](docs/media/desktop-settings.png)

## What leaves your profile

When enabled, the plugin lets an agent send selected text, URLs and drafts to `https://lenz.io/api/v1` using the profile's key. Scheduled and delegated runs can do this without a separate confirmation. Keep confidential material out of requests unless you have permission to share it with Lenz.

The plugin requests private visibility and disables webhooks on checks and reviews. Extraction sends the input and extraction options. The [extraction endpoint](https://lenz.io/api/v1/docs/) has no visibility or webhook fields.

## Tools

| Tool | What it does |
| --- | --- |
| `lenz_check` | Check specific statements or match citations to a URL, DOI or reference. |
| `lenz_extract` | Pull verifiable statements from text or a public URL. Narrow the selection with `focus`. |
| `lenz_review` | Examine a draft or public URL for factual, citation, math, visual, logic and reference issues. |
| `lenz_status` | Wait for a job to finish or explicitly cancel it with `cancel=true`. |
| `lenz_usage` | Read the connected account details and the active profile's verification settings. |

## Choose a verification mode

The profile's `mode` guides which claims to prioritize. Choose `light` for spot checks, `critical-only` for consequential claims, `moderate` for disputed details and `heavy` for a thorough audit. The default, `normal`, balances targeted checks with whole-draft reviews. Set `max_checks` to narrow an individual review.

## Read a result

Use `result` for the current verdict. A `needs_review` result calls for human judgment even if the legacy `outcome` says `clean`. Read `warnings` for gaps in coverage. Compact results include findings and the top sources. Set `detail="full"` to see the full response.

Checks, reviews and status requests wait for completion up to `wait_seconds`. Follow `next` to resume a running job or retry a temporary failure. A permanent failure keeps the job ID and ends polling. If submission times out before a job ID arrives, retry the same input with the returned `idempotency_key`. The plugin blocks redirects and uses the [Lenz API](https://lenz.io/developers) version `2026-10-11`.

## Changes in 2.0.1

Status replies retain the job ID and continuation action in both response formats. The plugin now preserves review warnings and rejects ambiguous cancellation flags.

[License](LICENSE) · [Report an issue](https://github.com/cygnostik/hermes-lenz/issues)
