# ASC Submission Pipeline

Automated App Store Connect metadata generation and submission for iOS
utility/productivity apps, built from LLM agents plus direct API calls. Success
is defined as the app version being **submitted to App Review** (`appVersionState`
entering `WAITING_FOR_REVIEW`), verified by reading Apple's live record — never by
an HTTP 200. Apple's review itself (approval → live, days to ~2-3 weeks) is out of
the tool's hands, so the run stops the moment the app is UNDER REVIEW rather than
blocking on it.

> Status: **fully wired and live-verified against real Apple.** The complete flow
> (validate → [manufacture ∥ provision app] → shape → deploy phases → submit →
> stop at UNDER REVIEW) runs via `python -m asc_pipeline` / `run_pipeline.py`. Verified **live**
> against App Store Connect (app id 6802196217): app creation over Iris, and over
> REST — name/subtitle/description/keywords/promo, content-rights, age rating, base
> price, territory availability, **in-app purchases + auto-renewable subscriptions
> (created, made available, priced)**, **screenshot upload**, and **App Privacy data
> types pushed over Iris and read back** (delete → create → publish). Live runs need
> filled `.env` credentials and — for app creation and the App Privacy push — a
> captured browser session. The App Privacy phase runs by default on every deploy
> (`deploy.skip_session` defaults to `false`; `true` is an explicit opt-out).
> See [GUIDE.md](GUIDE.md).
>
> Not doable by this pipeline (any metadata API): **uploading a build** — that
> requires a compiled binary from Xcode/Transporter. So a metadata-only app cannot
> reach "Add for Review" until a build exists, `review.contact_phone` is filled
> (Apple requires it), and App Privacy is published.

## Architecture

Two sections. Manufacture is a single in-process pass; deploy is durable and
phased. Manufacture reaches the network only for the LLM calls and the Agent-4
ASO harvest, and neither writes anything to Apple — the first mutating call to
App Store Connect is Phase 2.

```
input.json  (app, concept, legal, urls, privacy, review, deploy, monetization,
             products, media)
   │
   ▼  Input Validator  (hard-block on missing legal / DSA declarations)
   │
   ├───────────────► PROVISION APP  (runs concurrently with manufacture)
   │                   find app by bundle_id ─ exists? reuse its id
   │                   missing? register bundle ID (REST) → create app (Iris,
   │                   session cookies) → read back on REST. Idempotent; the
   │                   REST find is one GET overlapped with LLM latency.
   │
SECTION 1 — MANUFACTURE       LangGraph, 4 LLM agents + 1 pure step
   │   START ─fan out─► Agent-1 Content   (LLM → JSON → validate limits + ageRating → repair)
   │                    │
   │                    ├► Agent-4 ASO Keywords  (description in; live App Store SERP +
   │                    │                         competitor subtitles + autocomplete →
   │                    │                         reverse-SERP verify → ranked keywords)
   │                    └► Agent-4a ASO Writer   (LLM: ranked table + description →
   │                                              title suffix / subtitle / keywords)
   │                    Agent-2 Privacy   (LLM temp 0 → JSON → Apple privacy data-type names;
   │                                       skips the model entirely when nothing is collected)
   │                    Field Normalizer  (NO LLM — deterministic code:
   │                                       copyright/releaseType/territories/pricePoint)
   │                    (repair loop halts to human after N attempts; never defaults)
   │   converge ─────► aggregator → Submission  (bundle_id/sku passthrough intact,
   │                                              + reviewNotes + privacyUsages;
   │                                              name/subtitle/keywords from Agent-4a
   │                                              when the ASO spur produced them)
   ▼
Submission
   │
SECTION 2 — DEPLOY  (Postgres-durable job, halt boundary between phases)
   │   Phase 1  VALIDATE       offline: enums (OpenAPI) + limits (Apple docs)
   │   Phase 2  PUSH-API       JWT (ES256); idempotent reconcile; 429/5xx retried
   │                           in place, in-flight requests capped. Metadata,
   │                           pricing, review contact, IAPs + subscriptions
   │                           (create/avail/price), screenshots.
   │   Phase 3  PUSH-SESSION   Iris (session cookie); App Privacy data types —
   │                           delete → create → publish (runs by default; skip_session:true opts out)
   ▼
Hard manual Submit gate → create review submission → STOP: version UNDER REVIEW
(appVersionState = WAITING_FOR_REVIEW). Apple's review (approval → live) is not waited on.
```

**Which keyword lands in the title.** Apple weights the app name heaviest, so that
slot is decided by arithmetic in `aso_keywords.opportunity`, not by the model:
`popularity / (1 + log10(1 + difficulty))`, weighted by word count (a 2-word phrase
beats a generic single word and a narrow 3-word tail). Ranking by raw popularity
sends the title to unwinnable head terms — `browsing`, pop 66, whose top three
results carry ~1M ratings each. Ranking by Apple's tier is worse: on a live harvest
"highest-popularity EASY term" picked `desktop web browser` for a private AI
browser, tied with `private ai rewriter` and broken arbitrarily by the model. On
that same harvest, opportunity ranks `private` (pop 70 / 49k competitors) and
`web browser` first. Agent-4a receives the top four as a shortlist and may only
copy one of them; an off-list answer is snapped back to the top candidate in code,
never through a repair round trip. Terms whose words are all already in the
registered name are excluded — Apple indexes the name, so `Acme Browser: Browser`
spends the heaviest field on a word it already ranks for.

Autocomplete noise never reaches the title. Alphabet expansion asks Apple for
`private browser a`..`private browser z`, which returns real queries
(`private browser vpn`, `private browser incognito`) mixed with junk
(`private browser dip`, `private browser deluxe`, `web browser sms`). Reverse-SERP
cannot separate them — both return the same competitors, because the first two
words dominate the search. The modifier word is the discriminator: a real one is
vocabulary this niche or this app actually uses, so a candidate whose words are not
in the competitor titles, subtitles, descriptions, the app description or the seeds
is dropped **before** verification, which also saves the reverse-SERP search it
would have cost. On a live harvest this took 19 terms to 13 clean ones and cut the
run from 8.2s to 7.6s.

The 100-byte keyword field is then filled deterministically. Models stop early — a
live run returned `web,browsing`, 12 bytes used and 88 of Apple's budget wasted —
so whatever the writer leaves unspent is topped up from the same ranked list, in
the same order, skipping any word the name or subtitle already carries.

The top-up can only spend what the harvest found, which is why `ASO_CAP` defaults
to 48 rather than 24. Measured on one description: 24 → 15 keywords in 5.3s, 48 →
23 in 6.3s. That second buys the terms that actually fill the field — `blocker`
(popularity 64, difficulty 6,078, EASY) and `incognito` (57) are both invisible at
24 — and an end-to-end run at 24 shipped a 40-byte keyword field because the
harvest had no vocabulary left once the name and subtitle took their share.

The ASO spur is the one part of manufacture that touches the network, and the
only part that hangs off another agent — it consumes Agent-1's finished
description, so it cannot fan out from START. Agent-2 and the Normalizer keep
their own START edges and still run concurrently with it. A cold harvest costs
~5-15s (bounded-concurrency httpx, hard `ASO_TIMEOUT_SECONDS` deadline over every
App Store request, on-disk cache keyed by the description); a re-run of an
unchanged description costs nothing. It can never halt a deploy: a timeout, a transport failure, an empty
harvest or an exhausted writer repair loop all fall back to Agent-1's own
already-validated name/subtitle/keywords. `ASO_ENABLED=0` removes it entirely.

The dashboard loads the bundled `examples/*.json` from a picker (`GET /api/examples`,
`GET /api/examples/{name}`) as well as from the paste box. Before that the paste box
was the only way in, so hitting Validate on the untouched form reported
`app.version_string`, `concept.pitch` and the two `legal.*` radios every time — the
four fields that have no usable HTML default, while the `<select>` fields silently
had one. Names are matched against the published directory listing rather than
joined onto a path, and `examples/console/` is deliberately not offered: those are
App Store Connect console exports on a different schema, handled by
`console_importer.py`.

The dashboard shows the spur: a run's stage list gains an "ASO keywords harvested"
step driven by the pipeline's own `agent4_aso` log lines, and a finished run renders
the three fields it produced with their char/byte usage against Apple's caps, read
from the submission JSON rather than recomputed.

**Where the wall clock goes.** Measured end to end on `stepfun-ai/step-3.7-flash`:
Agent-1 320s, Agent-2 80s (concurrent with it), the ASO harvest 8s, Agent-4a 712s.
The LLM calls are the pipeline, not the network. Agent-4a is the one that does not
need a reasoning model — it copies one entry from a shortlist the code has already
ranked and writes ~30 characters — so `ASO_WRITER_MODEL` points it at a fast
instruct model while Agent-1 keeps the reasoning model for prose. Both clients
share one `KeyPool`; unset, there is one client and one model as before. Manufacture
makes at most three LLM calls (Agent-1, Agent-2, Agent-4a) and only two when the
input declares no data collection — Agent-2 short-circuits without calling a model.

Orchestration is a Postgres/SQLite job table + an async state machine, **not
Temporal** — the volume is low and human-gated, so durable resume from a job row
is enough. LangGraph is used only for the manufacture agent graph.

## Running it on another machine

A fresh clone is expected to pass `python tests/run_all.py` with **no `.env`, no
`secrets/`, no credentials** — the whole suite is offline. Verified by copying only
`git ls-files` into an empty tree and running it there; that check caught
`tests/test_importer.py` crashing with `FileNotFoundError` because
`examples/console/` was gitignored while the test reads its fixture, and
`tools/aso_rank.py` never shipping at all despite three docs telling you to run it.

Without credentials, `run_pipeline.py` and `python -m asc_pipeline run` exit 5 with
the missing variable names, the `.env` path they checked and whether python-dotenv
is installed — not a traceback. `validate-input`, `import-console` and the whole
dashboard form (including `/api/validate`) need no credentials at all.

## Directory map

| Path | Role | Status |
|---|---|---|
| [asc_pipeline/config.py](asc_pipeline/config.py) | Env/`.env` config (Pydantic, secrets redacted) | done, tested |
| [asc_pipeline/generation/submission.py](asc_pipeline/generation/submission.py) | `Submission` handoff object, exact ASC field names | done, tested |
| [asc_pipeline/validators/](asc_pipeline/validators/) | limits (Apple docs), OpenAPI enum reader, ported precheck | done, tested |
| [asc_pipeline/execution/auth/jwt_token.py](asc_pipeline/execution/auth/jwt_token.py) | ES256 JWT (port of fastlane `token.rb`) | done, tested |
| [asc_pipeline/generation/llm/pool.py](asc_pipeline/generation/llm/pool.py) | 2-key NVIDIA pool, token buckets, 429 reroute, breaker | done, tested |
| [asc_pipeline/generation/graph.py](asc_pipeline/generation/graph.py) | LangGraph fan-out: 2 LLM agents (Content / Privacy) + deterministic Normalizer + validators + repair + aggregate | done, tested |
| [asc_pipeline/generation/yaml_io.py](asc_pipeline/generation/yaml_io.py) | agent **JSON** output → dict (strips ``` fences; YAML loader only as a lenient fallback — nothing in the pipeline reads or writes `.yml`) | done |
| [asc_pipeline/validators/privacy_catalog.py](asc_pipeline/validators/privacy_catalog.py) | Apple App Privacy taxonomy — data-type/purpose names, name→token maps, dataProtections, and `usage_records()` (expands usages into the appDataUsage records to POST) | done |
| [asc_pipeline/execution/jobs.py](asc_pipeline/execution/jobs.py) | Durable job store (SQLite now, Postgres DDL noted) | done, tested |
| [asc_pipeline/execution/phase_runner.py](asc_pipeline/execution/phase_runner.py) | 3-phase runner, halt/resume, human-halt handling | done, tested |
| [asc_pipeline/execution/asc_client.py](asc_pipeline/execution/asc_client.py) | ASC REST client; idempotent reconcile, 429/5xx backoff, concurrency cap, reads `appVersionState` | done, tested |
| [asc_pipeline/raw_input.py](asc_pipeline/raw_input.py) | `input.json` contract, required-no-default legal fields | done |
| [asc_pipeline/input_validator.py](asc_pipeline/input_validator.py) | Input Validator (hard-block legal/DSA) | done |
| [asc_pipeline/generation/llm/nvidia_client.py](asc_pipeline/generation/llm/nvidia_client.py) | concrete NVIDIA client over the pool (per-agent, per-call temperature) | done |
| [asc_pipeline/generation/field_normalizer.py](asc_pipeline/generation/field_normalizer.py) | Field Normalizer — copyright / releaseType / territories / pricePoint, deterministic, replaces the former Agent-3 | done, tested |
| [asc_pipeline/generation/aso_keywords.py](asc_pipeline/generation/aso_keywords.py) | Agent-4 — description → SERP-verified ranked keywords (concurrent httpx, cached, deadline-bounded) | done, tested |
| [asc_pipeline/generation/aso_writer.py](asc_pipeline/generation/aso_writer.py) | Agent-4a — ranked terms + description gist → title suffix / subtitle / keywords, fitted to Apple's caps | done, tested |
| [asc_pipeline/generation/aso_score.py](asc_pipeline/generation/aso_score.py) | Pure keyword tokenizer + fitted popularity model — no network, no state | done, tested |
| [tools/aso_rank.py](tools/aso_rank.py) | Run the Agent-4 stage standalone on any description | done |
| [asc_pipeline/execution/plan.py](asc_pipeline/execution/plan.py) | deploy shaping into the 3 ASC resources | done |
| [asc_pipeline/execution/handlers.py](asc_pipeline/execution/handlers.py) | phase handlers bound to the ASC client | done |
| [asc_pipeline/execution/iris_client.py](asc_pipeline/execution/iris_client.py) | Iris backend client (cookie auth) — `POST /iris/v1/apps` app creation + App Privacy data usages (list/delete/create/publish); endpoints ported from tddworks/asc-cli and fastlane spaceship | done, **live-verified** |
| [asc_pipeline/execution/app_provision.py](asc_pipeline/execution/app_provision.py) | `ensure_app` — REST find → register bundle ID + Iris create → REST read-back; idempotent; runs concurrently with manufacture | done, **live-verified** |
| [asc_pipeline/execution/push_session.py](asc_pipeline/execution/push_session.py) | Phase-3 App Privacy push over Iris — delete-all → create per purpose×protection → publish; session-gated | done, **live-verified** |
| [asc_pipeline/execution/poller.py](asc_pipeline/execution/poller.py) | appVersionState poller | done |
| [asc_pipeline/orchestrator.py](asc_pipeline/orchestrator.py) + [asc_pipeline/__main__.py](asc_pipeline/__main__.py) | stages + `python -m asc_pipeline` CLI | done |
| [asc_pipeline/execution/auth/session.py](asc_pipeline/execution/auth/session.py) | storageState reader → `Cookie:` header (live-verified); hashcash port; interactive SRP-6a/2FA login path | reader done; SRP login **partial** |
| [asc_pipeline/execution/auth/chrome_session.py](asc_pipeline/execution/auth/chrome_session.py) | macOS: read + AES-decrypt the ASC session from your open Chrome's cookie store (Keychain key, 0600-cached), `itctx` 8h-expiry check, atomic storageState write — the primary session-capture path | done, tested (live Chrome 151) |
| [dashboard/server.py](dashboard/server.py) | Web form over the pipeline — validates via the same `PipelineInput` + `validate_input()` gate, checks ASC for the app, launches `run_pipeline.py` and streams its stages/log | done, **live-verified** |
| multi-worker claim/lease + shared rate limiter | needed before adding workers | **pending** |

## Ground truth

Field names and enums come from the vendored OpenAPI spec
`resources/openapi/latest.json` (openapi 3.0.1, `info.version 4.4.1`, 966 paths),
read at runtime — never hardcoded. Length limits are **not** in that spec nor in
fastlane; they live in [validators/limits.py](asc_pipeline/validators/limits.py)
with Apple-doc citations. Precheck curse-word hashes are vendored from fastlane.

## Quickstart

```bash
python3 -m venv .appstore && source .appstore/bin/activate
pip install -r requirements.txt
cp .env.example .env            # then fill ASC_ISSUER_ID and the two NVIDIA_API_KEYS
python tests/run_all.py         # offline test suite

# run the whole pipeline in one command:
python run_pipeline.py --input examples/01-wifi-analyzer.json --dry-run          # manufacture only, no deploy
python run_pipeline.py --input examples/01-wifi-analyzer.json                    # full flow, stops at manual submit gate
python run_pipeline.py --input examples/11-ai-browser-monetized.json --submit --wait    # IAPs+subs+screenshots+privacy, submit → stops UNDER REVIEW (--wait = wait for build processing first)

# or drive it from the browser form (compose + validate + deploy):
uvicorn dashboard.server:app --port 8787        # from the repo root, then open http://127.0.0.1:8787
```

Config details: [CONFIGURATION.md](CONFIGURATION.md). How to run each layer, the
end-to-end flow, known gaps and troubleshooting: [GUIDE.md](GUIDE.md). Complete,
validated `input.json` files in [examples/](examples/) — including the full
IAP/subscription/screenshot/privacy example `11-ai-browser-monetized.json`.

## What runs today

Verified **offline**, no network and no secrets — `python tests/run_all.py`
(14 files / 120 tests):

- **Manufacture graph** against any `LLMClient` implementation (a fake in tests).
- **Config** load, validation and secret redaction.
- **JWT** generation (ES256), and the full **deploy state machine** with halt/resume.
- **`AscClient`** against a mock Apple transport: reconcile, 429/5xx retry,
  concurrency cap, price points, territory availability.
- **App provisioning** against a mock Iris transport: the JSON:API create body,
  the five required headers, cookie extraction, and every `ensure_app` branch
  (existing app reused, missing app created + read back, bundle-ID registration,
  halt when no session or no name).

Verified **end-to-end against an in-memory ASC API** using the real
orchestrator, handlers and client code.

Verified **live against real App Store Connect** (app id 6802196217), each read
back from Apple's record — not an HTTP 200:

- **Manufacture** against live NVIDIA (2 LLM agents).
- **App creation** over Iris (`POST /iris/v1/apps`, session cookie) → `201`, read back on REST.
- **Metadata** name/subtitle/description/keywords/promotionalText, content-rights, age rating.
- **Pricing**: base price schedule; **IAPs** (create + price schedule); **subscriptions** (group → subscription → availability → UPFRONT price).
- **Screenshots**: reserve → upload bytes → commit (MD5) into the display-type set.
- **App Privacy**: data types pushed over Iris (delete-all → create per purpose×protection → publish), read back as `DEVICE_ID` / `PERFORMANCE_DATA` / `ADVERTISING_DATA`.

**Not done by this pipeline:** uploading a **build** (needs Xcode/Transporter — no
metadata API can do it). **Review contact** is pushed from `review.*`, but Apple
requires a phone number, so `review.contact_phone` must be non-empty to complete
that section. See Known gaps in [GUIDE.md](GUIDE.md).

## Design principles (locked)

- Hard-block, never default, on legal fields (export compliance, content rights, DSA).
- Live reconciliation over local state — Apple's record is the single source of truth.
- Read-back verify, not HTTP 200, as the completion signal. The PATCH response
  body *is* the read-back (Apple returns the full resource — verified in the
  vendored spec); `reconcile(..., verify=True)` forces a separate re-read.
- Transient Apple failures (429, 5xx) are retried inside the client, so they
  never spend a deploy-phase attempt.
- Keyword limit is UTF-8 **bytes** (100), not characters.
- Bundle ID is untouchable passthrough; SKU too, and it defaults to the bundle id when omitted (both are account-private identifiers, never customer-facing).
- The in-app-purchase disclosure appended to the description is deterministic code, not an LLM field — Apple requires exact renewal terms and functional Terms/Privacy links for subscriptions (Guideline 3.1.2) and rejects metadata for purchases the app doesn't offer (2.3.1). It is emitted verbatim from the declared `monetization` block, or not at all. When an input declares real `products` (IAPs/subscriptions) but omits `monetization`, the disclosure is derived from those products — so a pushed purchase can never ship without its disclosure. `whatsNew` is written only from a supplied `changelog`; `promotionalText` is always generated (the one field editable without a new build).
- App Privacy is legally load-bearing, so it is deterministic policy, not an LLM guess: every deployment publishes the fleet-standard label (`validators/privacy_catalog.STANDARD_PRIVACY_USAGES` — Device ID + Advertising Data for Third-Party Advertising, linked + used for tracking; Performance Data for Analytics, not linked), merged in unconditionally by `plan.to_deploy_plan` with no input required. `privacy.data_types` (Apple's exact data-type + purpose names) only ADDS the app's own collection on top — unioned, never weakening the standard — and, when present, overrides Agent-2's mapping of `collected` as the app-specific part.
- App creation and Privacy Data Types go through the Iris backend (session-cookie
  auth); bundle-ID registration and all metadata go through the REST API (JWT).
  App creation is guarded (REST find first) and read back on REST, so a resume
  never double-creates and everything downstream stays on the JWT client.
- `app.name` is the store name: it is used to create the app record AND pinned as
  the `appInfoLocalization` name during deploy (the LLM does not invent a store
  name). Apple enforces global name uniqueness, so a re-manufactured generic name
  collides with another account (`409 DUPLICATE.DIFFERENT_ACCOUNT`); pinning to the
  registered brand name reconciles cleanly and also removes that 409 from the
  deploy path. `app.user_access` (FULL / LIMITED) is recorded but NOT sent at
  creation — Apple has no such field on the create call; it is a separate roles step.
