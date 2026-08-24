# Configuration Guide

All configuration is environment-driven. `asc_pipeline/config.py` loads `.env`
(via python-dotenv) then the process environment and validates it with a
Pydantic v2 model. No secret is hardcoded anywhere in the code.

```python
from asc_pipeline.config import load_config
cfg = load_config()          # reads ./.env then os.environ
cfg.validate_runtime()       # checks the .p8 file actually exists
print(cfg.redacted())        # safe to log — issuer id and NVIDIA keys masked
```

## Files

| File | Committed? | Purpose |
|---|---|---|
| `.env.example` | yes | Template. Copy to `.env` and fill in. |
| `.env` | **no** (gitignored) | Your real values. Known non-secrets pre-filled; secrets are `REPLACE_*`. |
| `.gitignore` | yes | Blocks `.env`, `*.p8`, `secrets/`, `*.db` from ever being committed. |

The `.p8` private key is **never** stored in `.env` — only its filesystem path
(`ASC_P8_PATH`). `.gitignore` blocks `*.p8` as a second safety net.

## Secret vs non-secret

**Secret (never commit, never log in clear):**
`ASC_ISSUER_ID`, the `.p8` file at `ASC_P8_PATH`, every key in `NVIDIA_API_KEYS`,
and later `APPLE_ID` / `APPLE_SESSION_STATE_PATH`. In code these are held as
`SecretStr`; `Config.redacted()` masks them for logging.

**Not secret (safe to commit in the template):**
`ASC_KEY_ID` (it's in the `.p8` filename), all base URLs, model id, and every
tuning number.

## Variables

### App Store Connect JWT — consumed by `execution/auth/jwt_token.py`, `execution/asc_client.py`

| Var | Required | Default | Notes |
|---|---|---|---|
| `ASC_KEY_ID` | yes | — | JWT header `kid`. Taken from the key filename `AuthKey_<KEYID>.p8`. Yours: `9S4458AWD8`. |
| `ASC_ISSUER_ID` | yes | — | JWT payload `iss`. The Issuer ID (a UUID) shown above the keys table in ASC → Users and Access → Integrations → App Store Connect API. **Secret.** |
| `ASC_P8_PATH` | yes | — | Absolute path to the `AuthKey_*.p8` you downloaded once from ASC. If you lost it, you must revoke and re-issue — Apple shows it only once. |
| `ASC_TOKEN_DURATION` | no | `500` | Token lifetime in seconds. Default 500; **Apple max 1200 (20 min)** — `config.py` rejects anything outside 1..1200. The token backdates `iat` by 60s automatically (Apple rejects future-issued tokens). |
| `ASC_BASE_URL` | no | `https://api.appstoreconnect.apple.com` | Only change for testing against a proxy. |

### Apple-side pacing — consumed by `execution/asc_client.py`

Locale pushes fan out one request per locale, so an uncapped run on a
many-locale app manufactures the very 429s it then has to survive. These four
knobs bound the fan-out and absorb Apple's transient replies **inside** the
client, so a rate-limit or server blip never spends one of the three
`max_attempts_per_phase` the deploy state machine allows.

| Var | Required | Default | Notes |
|---|---|---|---|
| `ASC_MAX_CONCURRENCY` | no | `10` | Ceiling on in-flight ASC requests. Matches fastlane `deliver`'s thread cap (`fastlane_core/queue_worker.rb`). Lower it if you still see 429s. |
| `ASC_MAX_RETRIES` | no | `5` | Attempts per request before the error propagates and the phase halts. Covers 429 and 5xx only. |
| `ASC_BACKOFF_CAP_SECONDS` | no | `60` | Ceiling for the doubling 429 backoff (1s → 2s → 4s …). Apple's `Retry-After` header wins when present. |
| `ASC_SERVER_ERROR_DELAY` | no | `3` | Pause before retrying a `500` / `502` / `503` / `504`. These are Apple-side hiccups, not your bug. |

A non-429, non-5xx `4xx` is **never** retried — it means the request itself is
wrong, and repeating it cannot help.

### NVIDIA NIM key pool — consumed by `generation/llm/pool.py`

| Var | Required | Default | Notes |
|---|---|---|---|
| `NVIDIA_API_KEYS` | yes | — | **Comma-separated.** One key per NVIDIA account. Each key is rate-limited to **40 RPM**; two accounts → **80 RPM** combined. **Secret.** |
| `NVIDIA_BASE_URL` | no | `https://integrate.api.nvidia.com/v1` | OpenAI-compatible NIM endpoint. Either the API base (`.../v1`) or the full endpoint (`.../v1/chat/completions`) works — the client appends `/chat/completions` only if it isn't already there. |
| `NVIDIA_MODEL` | no | `meta/llama-3.1-70b-instruct` | Must support `guided_json` / structured output — verify for the model you pick before relying on it. |
| `NVIDIA_RPM` | no | `40` | Per-key ceiling used to size the token bucket. Do **not** set above your plan's real limit or you'll get 429s the pool can't prevent. |
| `NVIDIA_MAX_INFLIGHT` | no | = number of keys | Global concurrent-request cap. |
| `NVIDIA_COOLDOWN_SECONDS` | no | `5` | How long a key is benched after a 429 with no `Retry-After` header. |
| `NVIDIA_MAX_WAIT_SECONDS` | no | `120` | If the soonest key won't be free within this window, the pool raises `CircuitOpen` and the phase halts instead of hammering. |
| `NVIDIA_BREAKER_THRESHOLD` | no | `5` | Consecutive failures per key before the circuit opens. |

### Manufacture (LLM agent graph) — consumed by `generation/graph.py`

| Var | Required | Default | Notes |
|---|---|---|---|
| `LLM_MAX_ATTEMPTS` | no | `3` | Repair-loop cap per agent (Agent-1 content, Agent-2 privacy). On exhaustion the agent **halts to the human gate — it never defaults**. |
| `LLM_TEMPERATURE_CONTENT` | no | `0.7` | Agent-1 Content Generator. Also the NVIDIA client's default temperature. |
| `LLM_TEMPERATURE_PRIVACY` | no | `0.0` | Agent-2 Privacy Mapper. It is an LLM call (not deterministic); keep temperature at 0 so its data-type→Apple-token mapping is stable. The `dataProtections` are derived deterministically from the input flags, not by the model. |
| `LLM_TEMPERATURE_ASO` | no | `0.4` | Agent-4a ASO Writer. Lower than Agent-1 because it packs terms that are already verified rather than writing copy — it should not get creative with a keyword table. |
| `ASO_WRITER_MODEL` | no | *(= `NVIDIA_MODEL`)* | Model for Agent-4a only. Its job is to copy one entry from a shortlist the code already ranked and write ~30 characters of subtitle — selection, not reasoning. A reasoning model bills its whole chain of thought for that: **843s measured** on `stepfun-ai/step-3.7-flash`, against 320s for Agent-1 writing the entire 4000-character description in the same run. Point this at a fast instruct model and Agent-1 keeps the reasoning model where prose quality is decided. Empty, or the same string as `NVIDIA_MODEL`, means one client and one model for everything — no second connection is opened. Either way both clients share one `KeyPool`, so they never double-spend the RPM budget. |
| `LLM_REQUEST_TIMEOUT` | no | `180` | Per-request read timeout in seconds. Reasoning models (e.g. `step-3.7`) emit thinking tokens before the answer, so a non-streamed completion can take far longer than a normal instruct model. Raise if you see `ReadTimeout`. |

### Agent-4 ASO keyword harvest — consumed by `generation/aso_keywords.py`

Live App Store data, no Apple account and no key. Every value below is wall clock
on manufacture's critical path, because the spur runs **after** Agent-1 (it needs
the finished description). A cold harvest is roughly 10-15s; a re-run of the same
description inside the cache TTL is free. Nothing here can halt a deploy: on
timeout, transport failure or an empty harvest the run falls back to Agent-1's own
keywords and logs a warning.

| Var | Required | Default | Notes |
|---|---|---|---|
| `ASO_ENABLED` | no | `1` | `0` returns `None` from `build_aso_engine`, which makes the two ASO nodes no-op traversals — byte-for-byte the pre-Agent-4 listing and wall clock. |
| `ASO_CONCURRENCY` | no | `8` | Simultaneous iTunes requests. This is the single biggest latency lever: the reference serial implementation took ~110s, the same work at 8 in flight takes ~10-15s. Above ~12 Apple starts returning 403s, which the backoff absorbs at the cost of the speed you were buying. |
| `ASO_TIMEOUT_SECONDS` | no | `45` | Hard deadline covering **every App Store request** the harvest makes — seed validation included. The most a slow Apple endpoint can ever add to a deploy. The `ASO_SEED_LLM` generation is deliberately **not** charged against it: it is an LLM call governed by `LLM_REQUEST_TIMEOUT`, and billing a 164-594s generation to a 45s budget made the spur time out on every single run. |
| `ASO_CAP` | no | `48` | Candidates put through reverse-SERP verification; each costs one search. Measured live on one description: **24 → 15 keywords in 5.3s, 48 → 23 keywords in 6.3s**. That second is worth paying — `blocker` (popularity 64, difficulty 6,078, EASY) and `incognito` (57) were both invisible at 24, and an end-to-end run at 24 shipped a **40-byte** keyword field because the harvest had no vocabulary left once the name and subtitle took their share of it. |
| `ASO_APPS_PER_SEED` | no | `12` | Competitors pulled per seed — how much competitor vocabulary the harvest sees. |
| `ASO_ANCHORS` | no | `3` | Seed phrases alphabet-expanded (26 autocomplete calls each) for demand-side long-tail. The largest single request block. |
| `ASO_SUBTITLE_APPS` | no | `10` | Competitor product pages fetched for their subtitle — Apple's second-heaviest keyword field, absent from the public lookup API, so it costs a full page fetch each. |
| `ASO_SEED_LLM` | no | `0` | Let the pipeline's own LLM read the description for seed phrases. **Off by default**: it is one full generation on manufacture's critical path — 164s and 594s measured for the two manufacture calls on `stepfun-ai/step-3.7-flash` — against ~1-2s for the heuristic seeder. Both paths end in the same Apple autocomplete validation, which is what actually settles word sense; the LLM's edge is messy human input (typos, `smartTV`), and Agent-1's description is already clean prose. Worth turning on for `tools/aso_rank.py --llm`, where a human is waiting and quality beats latency. |
| `ASO_CACHE_DIR` | no | `output/aso/cache` | Harvests keyed by description + country + every knob above. |
| `ASO_CACHE_TTL_HOURS` | no | `168` | 7 days. A re-run of an unchanged description does zero HTTP and zero LLM calls. |

### Deploy — consumed by `execution/jobs.py`, `execution/phase_runner.py`

| Var | Required | Default | Notes |
|---|---|---|---|
| `JOB_DB_PATH` | no | `asc_jobs.db` | SQLite path for the durable job table. In production, point at a Postgres DSN (the schema in `jobs.py` maps 1:1 — `JSONB`, `TIMESTAMPTZ`). |
| `DEPLOY_MAX_ATTEMPTS_PER_PHASE` | no | `3` | After this many retriable failures in one phase, status becomes `FAILED` (needs human). A human-halt — e.g. session expiry — does **not** count against this. |

### Build-processing poller

These control the `--wait` behavior: waiting for a just-uploaded build to finish
Apple's PROCESSING before the review submission. They do **not** wait for Apple's
review — the run stops as soon as the app is submitted (UNDER REVIEW).

| Var | Required | Default | Notes |
|---|---|---|---|
| `POLL_INTERVAL_SECONDS` | no | `30` | How often to poll the build's processing state (and read `appVersionState`). |
| `POLL_TIMEOUT_SECONDS` | no | `3600` | Give up waiting for the build to reach `VALID` after this. The poller reads `appVersionState` (the enum that has `READY_FOR_DISTRIBUTION`), **not** the legacy `appStoreState`. |

### macOS Keychain prompts (Chrome cookie decryption)

Reading the App Store Connect session out of Chrome needs Chrome's AES key, which
lives in the login Keychain under **Chrome Safe Storage**. pyenv/Homebrew Python is
ad-hoc signed, so macOS will not durably honour "Always Allow" for it — the key is
therefore derived once and cached to `secrets/.chrome_safe_storage_key` (0600,
gitignored).

Prompt once, deliberately, and never again:

```bash
python -m asc_pipeline.execution.auth.chrome_session --cache-key
```

If you are still prompted repeatedly, the cache file has been deleted or the
Keychain entry changed (a Chrome reinstall regenerates it) — delete
`secrets/.chrome_safe_storage_key` and run the command above again. `--no-cache-key`
deliberately bypasses the cache and prompts on every run.

### Iris session auth (app creation + phase-3 privacy)

The session gates two things: creating a new app record (`POST /iris/v1/apps`) and
pushing App Privacy Data Types (phase 3). Reusing an existing app and every REST
operation (including bundle-ID registration) need no session. Without a session,
app creation halts for a human and the privacy phase is skipped.

**You normally set none of these.** On macOS the run reads the session straight
from your open Chrome ([chrome_session.py](asc_pipeline/execution/auth/chrome_session.py)):
if you are signed in to appstoreconnect.apple.com it is captured silently; if not,
you are prompted to log in. The captured session is written to
`secrets/asc_iris_session.json` and reused until its `itctx` 8-hour window lapses,
after which a stale session is detected and re-captured automatically. Decryption
uses the one AES key from your login Keychain (`Chrome Safe Storage`), cached at
`secrets/.chrome_safe_storage_key` (`0600`, gitignored) so the Keychain prompts at
most once. The env vars below are for overrides only.

| Var | Required | Default | Notes |
|---|---|---|---|
| `APPLE_ID` | no | — | Apple ID email for the Iris session. **Secret.** |
| `APPLE_SESSION_STATE_PATH` | no | `secrets/asc_iris_session.json` | Path to the `storageState`-shaped JSON holding the authenticated cookies (`myacinfo`, `itctx`, `dqsid`, …). Written by the Chrome capture; the Iris client flattens the apple.com cookies from it into the `Cookie:` header. Set this to point the flow at a session file elsewhere (e.g. one pre-captured in CI). Keep under `secrets/`; gitignored. |
| `APPLE_SESSION_CAPTURE` | no | `1` | `0`/`false` disables reading from Chrome (headless box with no display); the run then falls back to a pasted `Cookie:` header. |
| `APPLE_TRUST_REFRESH_TIMEOUT_SECONDS` | no | `60` | Seconds to wait for the trusted dedicated Chrome profile to silently re-mint a session before concluding Apple's ~30-day device trust has lapsed and an interactive 2FA login is needed. A trusted profile refreshes in seconds; this is only the give-up bound. |

### Misc

| Var | Required | Default | Notes |
|---|---|---|---|
| `LOG_LEVEL` | no | `INFO` | Standard Python logging level. |

## First-run checklist

1. `cp .env.example .env`
2. Fill `ASC_ISSUER_ID` and the two `NVIDIA_API_KEYS`. Confirm `ASC_P8_PATH` points at your real `.p8`.
3. `pip install -r requirements.txt`
4. Sanity check: `python -c "from asc_pipeline.config import load_config; c=load_config(); c.validate_runtime(); print(c.redacted())"` — this fails loudly if a required var is missing or the `.p8` path is wrong, and never prints a secret.
