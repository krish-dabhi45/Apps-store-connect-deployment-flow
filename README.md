# ASC Submission Pipeline

Automated App Store Connect metadata generation and submission for iOS
utility/productivity apps, built from LLM agents plus direct API calls. Success
is defined as the app version reaching `appVersionState = READY_FOR_DISTRIBUTION`,
verified by reading Apple's live record — never by an HTTP 200.

> Status: **fully wired and executable end-to-end.** The complete flow
> (validate → manufacture → shape → deploy phases → submit → poll) runs via
> `python -m asc_pipeline`. It has been verified end-to-end against an in-memory
> ASC API (real orchestrator/handlers/client code). Live runs need a real app in
> App Store Connect plus filled `.env` credentials; the Iris phase-3 privacy push
> (interactive 2FA) is the one path not exercisable headless — it's skippable and
> defaults off. See [GUIDE.md](GUIDE.md).

## Architecture

Two sections. Manufacture is a pure function; deploy is durable and phased.

```
input.json  (app, concept, legal, urls, privacy, review, deploy)
   │
   ▼  Input Validator  (hard-block on missing legal / DSA declarations)
   │
SECTION 1 — MANUFACTURE  (pure, no network)     LangGraph, 2 LLM agents + 1 pure step
   │   START ─fan out─► Agent-1 Content   (LLM → JSON → validate limits + ageRating → repair)
   │                    Agent-2 Privacy   (LLM temp 0 → JSON → Apple privacy data-type names;
   │                                       skips the model entirely when nothing is collected)
   │                    Field Normalizer  (NO LLM — deterministic code:
   │                                       copyright/releaseType/territories/pricePoint)
   │                    (repair loop halts to human after N attempts; never defaults)
   │   converge ─────► aggregator → Submission  (bundle_id/sku passthrough intact,
   │                                              + reviewNotes + privacyUsages)
   ▼
Submission
   │
SECTION 2 — DEPLOY  (Postgres-durable job, halt boundary between phases)
   │   Phase 1  VALIDATE       offline: enums (OpenAPI) + limits (Apple docs)
   │   Phase 2  PUSH-API       JWT (ES256); idempotent reconcile; 429/5xx retried
   │                           in place, in-flight requests capped
   │   Phase 3  PUSH-SESSION   Iris/SRP-6a; App Privacy Data Types (skippable)
   ▼
Poller waits on appVersionState == READY_FOR_DISTRIBUTION → hard manual Submit gate
```

Orchestration is a Postgres/SQLite job table + an async state machine, **not
Temporal** — the volume is low and human-gated, so durable resume from a job row
is enough. LangGraph is used only for the manufacture agent graph.

## Directory map

| Path | Role | Status |
|---|---|---|
| [asc_pipeline/config.py](asc_pipeline/config.py) | Env/`.env` config (Pydantic, secrets redacted) | done, tested |
| [asc_pipeline/contracts/submission.py](asc_pipeline/contracts/submission.py) | `Submission` handoff object, exact ASC field names | done, tested |
| [asc_pipeline/validators/](asc_pipeline/validators/) | limits (Apple docs), OpenAPI enum reader, ported precheck | done, tested |
| [asc_pipeline/auth/jwt_token.py](asc_pipeline/auth/jwt_token.py) | ES256 JWT (port of fastlane `token.rb`) | done, tested |
| [asc_pipeline/llm/pool.py](asc_pipeline/llm/pool.py) | 2-key NVIDIA pool, token buckets, 429 reroute, breaker | done, tested |
| [asc_pipeline/manufacture/graph.py](asc_pipeline/manufacture/graph.py) | LangGraph fan-out: 2 LLM agents (Content / Privacy) + deterministic Normalizer + validators + repair + aggregate | done, tested |
| [asc_pipeline/manufacture/yaml_io.py](asc_pipeline/manufacture/yaml_io.py) | agent **JSON** output → dict (strips ``` fences; YAML loader only as a lenient fallback — nothing in the pipeline reads or writes `.yml`) | done |
| [asc_pipeline/validators/privacy_catalog.py](asc_pipeline/validators/privacy_catalog.py) | Apple privacy tokens (dataProtections set, token pattern) | done |
| [asc_pipeline/deploy/jobs.py](asc_pipeline/deploy/jobs.py) | Durable job store (SQLite now, Postgres DDL noted) | done, tested |
| [asc_pipeline/deploy/state_machine.py](asc_pipeline/deploy/state_machine.py) | 3-phase runner, halt/resume, human-halt handling | done, tested |
| [asc_pipeline/deploy/asc_client.py](asc_pipeline/deploy/asc_client.py) | ASC REST client; idempotent reconcile, 429/5xx backoff, concurrency cap, reads `appVersionState` | done, tested |
| [asc_pipeline/contracts/input.py](asc_pipeline/contracts/input.py) | `input.json` contract, required-no-default legal fields | done |
| [asc_pipeline/validators/input_validator.py](asc_pipeline/validators/input_validator.py) | Input Validator (hard-block legal/DSA) | done |
| [asc_pipeline/llm/nvidia_client.py](asc_pipeline/llm/nvidia_client.py) | concrete NVIDIA client over the pool (per-agent, per-call temperature) | done |
| [asc_pipeline/manufacture/normalizer.py](asc_pipeline/manufacture/normalizer.py) | Field Normalizer — copyright / releaseType / territories / pricePoint, deterministic, replaces the former Agent-3 | done, tested |
| [asc_pipeline/deploy/plan.py](asc_pipeline/deploy/plan.py) | deploy shaping into the 3 ASC resources | done |
| [asc_pipeline/deploy/handlers.py](asc_pipeline/deploy/handlers.py) | phase handlers bound to the ASC client | done |
| [asc_pipeline/deploy/poller.py](asc_pipeline/deploy/poller.py) | appVersionState poller | done |
| [asc_pipeline/orchestrator.py](asc_pipeline/orchestrator.py) + [asc_pipeline/__main__.py](asc_pipeline/__main__.py) | stages + `python -m asc_pipeline` CLI | done |
| [asc_pipeline/auth/session.py](asc_pipeline/auth/session.py) | hashcash port (done); full Iris SRP-6a/2FA login | **partial** |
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
python run_pipeline.py --input examples/01-free-utility-ios.json --dry-run          # manufacture only, no deploy
python run_pipeline.py --input examples/01-free-utility-ios.json                    # full flow, stops at manual submit gate
python run_pipeline.py --input examples/01-free-utility-ios.json --submit --wait    # also submit + poll to READY_FOR_DISTRIBUTION
```

Config details: [CONFIGURATION.md](CONFIGURATION.md). How to run each layer, the
end-to-end flow, known gaps and troubleshooting: [GUIDE.md](GUIDE.md). Seven
complete, validated `input.json` files: [examples/](examples/).

## What runs today

Verified **offline**, no network and no secrets — `python tests/run_all.py`
(8 files / 61 tests):

- **Manufacture graph** against any `LLMClient` implementation (a fake in tests).
- **Config** load, validation and secret redaction.
- **JWT** generation (ES256), and the full **deploy state machine** with halt/resume.
- **`AscClient`** against a mock Apple transport: reconcile, 429/5xx retry,
  concurrency cap, price points, territory availability.

Verified **end-to-end against an in-memory ASC API** using the real
orchestrator, handlers and client code.

**Never exercised against live Apple or live NVIDIA.** Those runs need a real app
in App Store Connect and filled `.env` credentials. One path remains unproven
regardless: the Iris phase-3 privacy push (interactive 2FA, skippable and off by
default). See Known gaps in [GUIDE.md](GUIDE.md).

## Design principles (locked)

- Hard-block, never default, on legal fields (export compliance, content rights, DSA).
- Live reconciliation over local state — Apple's record is the single source of truth.
- Read-back verify, not HTTP 200, as the completion signal. The PATCH response
  body *is* the read-back (Apple returns the full resource — verified in the
  vendored spec); `reconcile(..., verify=True)` forces a separate re-read.
- Transient Apple failures (429, 5xx) are retried inside the client, so they
  never spend a deploy-phase attempt.
- Keyword limit is UTF-8 **bytes** (100), not characters.
- Bundle ID and SKU are untouchable passthrough.
- Privacy Data Types go through Iris (session auth), not the REST API.
