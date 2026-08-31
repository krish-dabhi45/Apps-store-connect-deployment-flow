# Running the Pipeline

Every command here has been executed against this codebase. Anything not yet
implemented is tagged **[PLANNED]** with the missing piece named — nothing in
this guide is aspirational without that tag.

Legend: **[NOW]** works today · **[MOCK]** works against an offline mock, live
path untested · **[PLANNED]** not implemented.

---

## 0. One-time setup **[NOW]**

```bash
cd /Users/mach/Research/Apps-store-connect-deployment-flow
python3 -m venv .appstore
source .appstore/bin/activate
pip install -e .          # deps come from pyproject.toml; -e keeps `asc-pipeline` on this checkout
```

Dependencies (including `fastapi`, `uvicorn`, `Jinja2` for the web dashboard in
[section 6](#6-web-dashboard-verified)) are declared in `pyproject.toml` — there
is no `requirements.txt`. Installing editable (`-e`) means the `asc-pipeline`
command and `python -m asc_pipeline` both run this source, and future edits are
live on restart.

Then write the config. The tool reads it from the **config home**
`~/.asc-pipeline/.env` (not the repo), so use the setup command — or the
dashboard's **Configuration** card — which creates it there:

```bash
asc-pipeline setup        # prompts for ASC keys + NVIDIA keys, writes ~/.asc-pipeline/.env
```

Sanity-check config without printing a secret:

```bash
python -c "from pathlib import Path; from asc_pipeline.config import load_config; \
c=load_config(Path.home()/'.asc-pipeline/.env'); c.validate_runtime(); print(c.redacted())"
```

This fails loudly if the `.p8` path is missing or wrong.

---

## 1. Run the offline suite **[NOW]**

No network, no secrets. The fastest proof the core works.

```bash
python tests/run_all.py          # 14 files / 120 tests
```

Run one layer at a time:

| Command | Covers | Tests |
|---|---|---|
| `python tests/test_foundation.py` | contracts, validators, JWT (ES256) | 5 |
| `python tests/test_config.py` | env loading, secret redaction, bounds | 6 |
| `python tests/test_pool.py` | NVIDIA key pool: 80 RPM ceiling, 429 reroute, breaker | 3 |
| `python tests/test_nvidia_client.py` | NVIDIA client: streaming, retry, 429 reroute | 8 |
| `python tests/test_manufacture.py` | agent graph: parallel fan-out, repair loop, aggregate | 13 |
| `python tests/test_input_and_plan.py` | input hard-blocks + deploy-plan shaping | 16 |
| `python tests/test_importer.py` | ASC-console document → PipelineInput import | 6 |
| `python tests/test_bundle_id_flow.py` | bundle_id passthrough end-to-end | 2 |
| `python tests/test_deploy.py` | job store + phase halt/resume | 6 |
| `python tests/test_asc_client.py` | reconcile, retry/backoff, concurrency cap | 11 |
| `python tests/test_pricing_availability.py` | price points, territory availability | 5 |
| `python tests/test_app_provision.py` | Iris create body/headers, cookie extraction, `ensure_app` find/create/register/halt | 12 |

---

## 2. Run the manufacture graph **[NOW]**

Three branches run concurrently: Agent-1 Content and Agent-2 Privacy call the
model, the Field Normalizer does not. Agent-1's branch continues into the ASO
spur — Agent-4 turns its finished description into SERP-verified keywords and
Agent-4a packs them into name/subtitle/keywords. Each agent's system prompt fixes
a **JSON** output shape, which is then parsed and validated against the exact
expected shape (limits, enums). Supply your own client:

```python
import asyncio
from asc_pipeline.generation.graph import run_manufacture

concept = {
    "bundle_id": "com.acme.photo", "sku": "ACME01", "versionString": "1.0.0",
    "copyright": "2026 Acme Inc.", "primaryCategory": "PHOTO_AND_VIDEO", "locale": "en-US",
    "pitch": "a fast photo editor",
    # For Agent-2; set collects_data False if the app collects nothing:
    "privacy": {"collects_data": False, "collected": []},
}

class MyClient:
    # system_prompt is the agent's guardrail prompt (it identifies the agent and
    # fixes the JSON output shape); return the model's JSON text. Agent-2 is
    # called at temperature 0.0.
    async def generate(self, system_prompt, user_prompt, repair_feedback=None, temperature=None):
        ...

out = asyncio.run(run_manufacture(MyClient(), concept, max_attempts=3, privacy_temperature=0.0))
print(out["submission"])   # None if any step halted; findings explain why
print(out["findings"])
```

Behaviour you can rely on: the three steps run **concurrently**; each validates
its output against the exact expected shape (field limits, ageRating enums,
privacy data-type/purpose names, release/territory/price formats); on a
JSON-parse or validation failure the output is regenerated with the exact error
fed back, up to `max_attempts`, then **halts to a human gate — never defaults**.

> Agent-2 skips the model entirely when the input declares no data collection, and
> the **Field Normalizer makes no network call at all** — copyright, `releaseType`,
> territories and price are deterministic transforms of `input.json`, validated by
> the same `normalize_rules` checks that used to police the model's answer.

> **The ASO spur** (`aso=` on `run_manufacture`) is opt-in per call and enabled by
> default from `.env` (`ASO_ENABLED=1`). Pass `aso=None` — the default when you
> call `run_manufacture` yourself — and the two ASO nodes are no-op traversals, so
> the listing and the wall clock are exactly what they were before Agent-4 existed.
> With an engine, expect ~5-15s for a cold harvest and nothing for a re-run of an
> unchanged description. `ASO_SEED_LLM` is off by default — turning it on adds one
> full generation (minutes on a reasoning model) ahead of any App Store request. It never halts: a timeout, a transport failure, an empty
> harvest or an exhausted writer repair loop all ship Agent-1's own
> already-validated name/subtitle/keywords instead.
>
> ```python
> from asc_pipeline.generation.aso_keywords import AsoEngine
> out = await run_manufacture(client, concept, aso=AsoEngine(), aso_temperature=0.4)
> ```
>
> To see the harvest on its own, without the graph:
> `python tools/aso_rank.py --desc "your app description" --llm`

---

## 2b. Release, availability and price in `input.json` **[NOW]**

These three blocks are optional. Omit `availability` or `price` and the pipeline
leaves Apple's current setting untouched — it never invents a territory list or a
price. See [examples/31-trakvo-expenses.json](examples/31-trakvo-expenses.json), or [examples/](examples/)
for seven complete inputs covering every combination that changes behaviour.

```jsonc
"release": {
  "release_type": "MANUAL",              // MANUAL | AFTER_APPROVAL | SCHEDULED
  "scheduled_release_date": "2026-03-01" // required iff SCHEDULED, forbidden otherwise
},
"availability": {
  "all_territories": true,               // every storefront + ones Apple adds later
  "territories": []                      // or an explicit alpha-3 list; not both
},
"price": {
  "base_territory": "USA",
  "amount": "0.00",                      // exact price-tier amount; "0.00" is free
  "currency": "USD"
}
```

Rules enforced at input time (a violation blocks before any LLM call is paid for):

| Rule | Why |
|---|---|
| `SCHEDULED` requires `scheduled_release_date`; any other type forbids it | a scheduled release with no date silently becomes manual |
| `all_territories` and a non-empty `territories` list are mutually exclusive | the two express different intents; picking one for you would be a guess |
| territories must be uppercase alpha-3 (`USA`, `GBR`, `IND`) | these are Apple's territory IDs, not ISO-2 country codes |
| `amount` must match `^\d+\.\d{2}$` | it is compared to Apple's price-point `customerPrice` as a Decimal |

---

## 2c. In-app purchases and the version changelog **[NOW]**

`monetization` describes what the app sells *inside* the app (distinct from
`price`, the download price), and `concept.changelog` lists what changed in this
version. Both are optional; both are sourced, never invented.

```jsonc
"concept": {
  "pitch": "…",
  "changelog": ["added a weekly report", "fixed a crash on export"]  // omit for a first release
},
"monetization": {
  "subscription_plans": ["Weekly", "Yearly"],   // auto-renewable periods actually offered
  "one_time_purchases": ["credit packs"],        // non-renewing / consumable
  "terms_url": "https://example.com/terms",       // REQUIRED with subscriptions
  "privacy_url": "https://example.com/privacy"    // REQUIRED with subscriptions
}
```

What each drives:

- **`monetization`** → a deterministic disclosure block appended verbatim to the
  end of the description (not written by the model). For the block above it reads:
  `Subscription Details` / `- Weekly and yearly plans, plus one-time credit packs`
  / the Apple-required payment, auto-renew and cancel lines / `Terms:` / `Privacy:`.
  One-time-only purchases omit the auto-renew lines. No purchases → no block.
- **`concept.changelog`** → Agent-1 writes `whatsNew` as one bullet per listed
  change and nothing else. Empty changelog → empty `whatsNew` (first release).
- **`promotionalText`** is now always generated (the only listing field you can
  change without shipping a new build), grounded in the input.

Rules enforced at input time:

| Rule | Why |
|---|---|
| `subscription_plans` present ⇒ `terms_url` and `privacy_url` required and must be real `http(s)` URLs | Apple Review Guideline 3.1.2 — a missing or `[placeholder]` link is a guaranteed rejection |
| the disclosure is emitted from `monetization`, or derived from `products` when `monetization` is omitted | Guideline 2.3.1 forbids advertising purchases the app doesn't offer — deriving from the real `products` guarantees a pushed purchase always carries its disclosure |

`release_type` defaults to `MANUAL` — the only value that never publishes without
a human acting.

`monetization` is disclosure *text* only. To actually **create and price** the
purchases, declare them in `products` (next section).

---

## 2d. Products, screenshots, App Privacy, review contact **[NOW, live-verified]**

These blocks are deterministic passthrough — pushed verbatim, never invented by the
model — and each was verified live against a real app (read back from Apple).

```jsonc
"products": {                         // PUSH-API creates + prices these (JWT)
  "base_territory": "USA",
  "in_app_purchases": [
    { "name": "Remove Ads", "product_id": "com.x.removeads",
      "type": "NON_CONSUMABLE", "price": "4.99" }   // CONSUMABLE / NON_CONSUMABLE / NON_RENEWING_SUBSCRIPTION
  ],
  "subscription_group": "Pro",        // required when subscriptions present
  "subscriptions": [
    { "name": "Pro Yearly", "product_id": "com.x.pro.yearly",
      "period": "ONE_YEAR", "price": "49.99" }       // ONE_WEEK…ONE_YEAR
  ]
},
"media": {                            // PUSH-API uploads to the primary locale
  "screenshots": [
    { "display_type": "APP_IPHONE_65",              // must match the image dimensions
      "files": ["/abs/path/1.jpg", "/abs/path/2.jpg"] }
  ]
},
"privacy": {                          // OPTIONAL — app-specific ADDITIONS only, see below
  "data_types": [                     // PUSH-SESSION pushes these over Iris (App Privacy)
    { "data_type": "Photos or Videos", "linked_to_identity": false,
      "used_for_tracking": false, "purposes": ["App Functionality"] }
  ]
},
"review": {                           // PUSH-API writes appStoreReviewDetail
  "contact_first_name": "…", "contact_last_name": "…",
  "contact_email": "…", "contact_phone": "+1…"       // phone REQUIRED by Apple to complete the section
}
```

- **`products`** — idempotent: find-by-`product_id` first, skip pricing when a price
  already exists. IAP = create → price schedule. Subscription = group → subscription
  → availability (enables the UPFRONT plan) → UPFRONT price. Price is matched to a
  price point by exact decimal in `base_territory`.
- **`media.screenshots`** — reserve → PUT bytes → commit (MD5); a display-type set
  that already has screenshots is left alone. `display_type` must match the image
  dimensions or Apple rejects on upload (e.g. `APP_IPHONE_65` = 1242×2688 / 1284×2778).
- **`privacy` (usually omitted)** — every deployment automatically publishes the
  fleet-standard App Privacy label
  (`validators/privacy_catalog.STANDARD_PRIVACY_USAGES`): **Device ID**
  (not linked, used for tracking) and **Advertising Data** (linked to identity,
  used for tracking) for Analytics + Third-Party Advertising, plus
  **Performance Data** for Third-Party Advertising + Analytics (not linked,
  no tracking). It is merged
  into every plan by `plan.to_deploy_plan` — it is not an input field and cannot
  be turned off from input (`deploy.skip_session: true` is the only way to leave
  App Privacy in ASC untouched). Declare `privacy.data_types` (Apple's exact
  data-type and purpose names) only for data the app itself collects beyond the
  ad SDK; entries are **unioned** with the standard — purposes merge, and
  linked/tracking flags can only strengthen, never weaken. When present,
  `data_types` overrides Agent-2's mapping of `privacy.collected` as the
  app-specific part. The phase runs by default (`deploy.skip_session` defaults to
  false) and needs a captured session; `skip_session: true` is the explicit opt-out.
- **`review`** — pushed to `appStoreReviewDetail`. Apple **requires a phone number**;
  an empty `contact_phone` leaves the Contact Information section incomplete.

---

## 3. Generate an ASC JWT **[NOW]** and reconcile a resource **[MOCK]**

The reconcile logic runs today against a mock transport (`tests/test_asc_client.py`).
The live path is the same code with a real base URL and credentials.

```python
from asc_pipeline.config import load_config
from asc_pipeline.execution.auth.jwt_token import JWTConfig, TokenProvider

cfg = load_config(); cfg.validate_runtime()
tp = TokenProvider(JWTConfig.from_p8_file(cfg.asc_key_id,
                                          cfg.asc_issuer_id.get_secret_value(),
                                          cfg.asc_p8_path,
                                          duration=cfg.asc_token_duration))
print(tp.token()[:24], "...")   # ES256 JWT for api.appstoreconnect.apple.com
```

The token is cached and refreshed proactively at `exp − 60s`, so an in-flight
request never carries an expired token.

### How the client paces itself against Apple

`AscClient` handles Apple's transient failures in place rather than letting them
reach the phase runner, where each one would burn an attempt and eventually mark
the job `FAILED`:

| Reply | Behaviour |
|---|---|
| `429` | Wait and retry. Honours `Retry-After`; otherwise backs off 1s → 2s → 4s, capped by `ASC_BACKOFF_CAP_SECONDS`. |
| `500 / 502 / 503 / 504` | Wait `ASC_SERVER_ERROR_DELAY` (default 3s) and retry. |
| other `4xx` | Raise immediately — a client-side bug, retrying cannot fix it. |
| in-flight requests | Capped at `ASC_MAX_CONCURRENCY` (default 10). |

Retries are bounded by `ASC_MAX_RETRIES` (default 5); after that the error
propagates and the phase halts normally.

---

## 4. Drive the deploy state machine **[NOW]**

Job store, halt/resume and skip-session work today with the real handlers in
`execution/handlers.py`, or with your own for testing:

```python
import asyncio
from asc_pipeline.execution.jobs import JobStore, Phase
from asc_pipeline.execution.phase_runner import run

store = JobStore("asc_jobs.db")     # sqlite; Postgres DSN in production
store.create("job-1", {"bundle_id": "com.acme.photo"})

async def validate(job): ...        # Phase 1: offline checks
async def push_api(job): ...        # Phase 2: AscClient.reconcile per resource
async def push_session(job): ...    # Phase 3: Iris privacy types

handlers = {Phase.VALIDATE: validate, Phase.PUSH_API: push_api, Phase.PUSH_SESSION: push_session}
job = asyncio.run(run("job-1", store, handlers, max_attempts_per_phase=3))
print(job.status, job.phase, job.last_error)
```

A phase that raises halts and persists; re-running `run("job-1", ...)` resumes at
the failed phase only. `HaltForHuman` (e.g. session expiry) does not count
against the attempt cap.

Handlers are idempotent by construction: each reads the live record, diffs, and
writes only what differs — so a resume never double-applies.

---

## 5. Full end-to-end flow **[NOW]**

**The whole pipeline is one command** — `python -m asc_pipeline run` (installed as
`asc-pipeline run`). Run it in this order (using any input file):

```bash
# 1. SAFE FIRST — no Apple contact at all. Just see the generated listing.
python -m asc_pipeline run --input examples/30-nyxel-wallpapers.json --dry-run

# 2. DEPLOY — validate → manufacture ∥ create-or-find the app → push metadata,
#    then STOP at the manual submit gate. If the app does not exist yet it is
#    created here (needs an App Store Connect session — see below).
python -m asc_pipeline run --input examples/30-nyxel-wallpapers.json

# 3. FULL — deploy AND submit to App Review in one shot, no gate:
python -m asc_pipeline run --input examples/30-nyxel-wallpapers.json --submit --wait
```

`--submit` is the "full" path: after a successful deploy it creates the App Review
submission instead of stopping at the manual gate. `--wait` first waits for a
still-PROCESSING build to finish before submitting. The `run` command is
non-interactive — there is no "type yes" confirmation (the dashboard is the gated
surface; on the CLI the flag *is* the intent).

> ⚠️ Step 2 creates a **real app record** in your App Store Connect account and
> pushes real metadata. Always run step 1 (`--dry-run`) first — it calls only the
> LLM, never Apple, and prints exactly what would be pushed. `--submit` is the only
> flag that submits to App Review.

Prerequisites (one-time): a filled config (`asc-pipeline setup`, or the dashboard's
**Configuration** card) with `ASC_ISSUER_ID` and the two `NVIDIA_API_KEYS` (see
[CONFIGURATION.md](CONFIGURATION.md)). `--dry-run` needs only the NVIDIA keys;
deploy and submit also use the `.p8` for the ASC API.

The `run` flags, plus the standalone submit for a job left at the gate:

```bash
python -m asc_pipeline run --input <file>                 # validate + manufacture -> deploy, stop at submit gate
python -m asc_pipeline run --input <file> --dry-run       # manufacture + shape only, no Apple contact
python -m asc_pipeline run --input <file> --submit --wait # also submit after deploy (--wait: wait for build processing)
python -m asc_pipeline submit --job <job-id> --wait       # submit a job that deployed earlier and stopped at the gate
```

The module CLI exposes these subcommands (`python -m asc_pipeline --help`):

```bash
python -m asc_pipeline validate-input --input examples/31-trakvo-expenses.json   # check input.json, run nothing
python -m asc_pipeline run --input examples/31-trakvo-expenses.json              # validate -> manufacture -> deploy
python -m asc_pipeline run --input examples/31-trakvo-expenses.json --dry-run    # manufacture + shape only, prints the Submission
python -m asc_pipeline submit --job <job-id> --wait                # create the review submission, then stop UNDER REVIEW (--wait = wait for build processing first)
python -m asc_pipeline import-console --input <console.json> --out input.json     # convert a console-shaped doc
```

### App creation happens inside the E2E run — no separate step **[NOW]**

If the input's `bundle_id` has no app record yet, the same `asc-pipeline run`
command creates it as part of the flow. Creation needs an App Store Connect
session — the one thing that cannot be automated is Apple's 2FA login. The run
gets the session by **reading the Chrome you already use**, only when an app
actually needs creating, and never for an app that already exists or for
`--dry-run`.

**How the session is obtained (macOS):** the run reads Chrome's on-disk cookie
store directly (`chrome_session.capture`), decrypting it with the one AES key
from your login Keychain (`Chrome Safe Storage`). That key is cached at
`secrets/.chrome_safe_storage_key` (mode `0600`, gitignored), so macOS prompts to
release it **at most once** — ad-hoc-signed Python cannot be granted a durable
"Always Allow", so the cache, not the OS, is what stops repeat prompts.

- **Already signed in to appstoreconnect.apple.com in Chrome** → the session is
  read silently, no prompt at all.
- **Not signed in / session expired** → the run prints the instruction below and
  polls your Chrome every 3s until you finish login+2FA, then continues:

```
$ python -m asc_pipeline run --input examples/31-trakvo-expenses.json

App 'ds.wifianalyzer.com' has no record yet and will be CREATED, which needs an
App Store Connect session.
Reading it from your Chrome — if you are not signed in to
appstoreconnect.apple.com, you will be prompted to (up to 300s).

  No valid App Store Connect session found in Chrome.
  1. In your Chrome, open:  https://appstoreconnect.apple.com/login
  2. Sign in and finish 2FA.
  3. Leave the tab open — this will pick up the session automatically.
```

The captured session is saved to `secrets/asc_iris_session.json` (gitignored) and
reused automatically until the `itctx` cookie's 8-hour window lapses; later runs —
including for other new apps — do not prompt again. A **stale** saved session is
detected up front (the `itctx` expiry check in `session_freshness`) and silently
re-captured, so you never send a doomed request to Iris and get a 401.

You can pre-capture the session out of band with the standalone command (handy to
do the one Keychain approval before an unattended run):

```bash
python -m asc_pipeline.execution.auth.chrome_session -o secrets/asc_iris_session.json
python -m asc_pipeline.execution.auth.chrome_session --check   # report status only
```

**Non-macOS, or Chrome unreadable** → the run falls back to pasting a `Cookie:`
header (DevTools → Network → any appstoreconnect.apple.com request → Request
Headers → Cookie). Press Enter with no input to skip creation; the run halts with
a clear message and no app is created (existing apps are still reused). To point
the flow at a session file elsewhere (e.g. CI), set `APPLE_SESSION_STATE_PATH` in
`.env`.

Note: the Iris create payload is **live-verified** — it created a real app
(`201`, read back on REST). The same Iris session also drives the phase-3 App
Privacy push (below), also live-verified.

`run` stops at the manual submit gate and prints the exact `submit` command with
the job id filled in. There is no separate `manufacture`, `deploy` or `poll`
subcommand — `run --dry-run` covers manufacture, and `submit` creates the review
submission (`--wait` first waits for the build to finish processing, then stops
once the app is UNDER REVIEW).

Exit codes: `0` ok · `2` input blocked · `3` manufacture halt · `4` deploy
halt/failure · `5` other error.

What happens, in order:

1. **Input Validator** — fills fleet defaults for every omitted key (see the `input.json` contract in `raw_input.py`), then hard-blocks on an *explicit* unconfirmed DSA declaration or a subscription missing its Terms/Privacy URL, before any LLM call costs money.
2. **Manufacture ∥ Provision app (concurrent)** — manufacture runs Agent-1 Content and Agent-2 Privacy plus the deterministic Field Normalizer, each validated and repaired on failure, and continues Agent-1's branch into Agent-4 (ASO keyword harvest, live App Store) and Agent-4a (ASO writer); at the same time `ensure_app` finds the app by `bundle_id` and, if it does not exist, registers the bundle ID (REST) and creates the app on the Iris backend, then reads it back on REST. The two share no data, so provisioning hides under LLM latency — for an existing app it is a single overlapped GET. The resolved app id is seeded into the job so the deploy phase skips its own lookup.
3. **Deploy shaping** — splits fields across three ASC resources (AppInfoLocalization / AppStoreVersionLocalization / AppStoreVersion); `bundle_id` and SKU pass through untouched.
4. **Deploy phases** — VALIDATE → PUSH-API (JWT, reconcile; uses the pre-resolved app id) → PUSH-SESSION (Iris), each durable and resumable.
5. **Stop at the manual Submit gate** — `run` never auto-submits. It prints the `submit` command to run after you review in App Store Connect.
6. **Submit → UNDER REVIEW** — `--submit` (or the `submit` subcommand) creates the review submission and STOPS with a success banner: the version is now `WAITING_FOR_REVIEW`. Apple's review (approval → live, a few days to ~2-3 weeks) is not waited on; `--wait` only waits for the build to finish processing before submitting.

Live prerequisites: a filled `.env` (issuer id + NVIDIA keys). The app record is
created automatically when it does not exist — that needs an App Store Connect
session (read from your Chrome, or `APPLE_SESSION_STATE_PATH`) and a non-empty
`app.name`; without a session, provisioning halts for a human instead of creating.
An existing app for the input's `bundle_id` is simply reused (no session needed).
The phase-3 App Privacy push runs by default (`deploy.skip_session` defaults to
false); only an explicit `skip_session: true` in the input skips it, letting the
flow complete to the manual gate without touching the published label.
When enabled, it pushes the plan's privacy usages over Iris (diff against the
existing records → delete only records outside the label, create only missing
ones, one `appDataUsage` per purpose×protection → publish; Apple 409s deletes
of tracking records once a binary declares ATT, so matching records are left
in place and un-deletable stale ones are skipped) — always at least the
fleet-standard label (`STANDARD_PRIVACY_USAGES`), plus any app-specific
`privacy.data_types` unioned in — and is **live-verified** against a real app
(read back as `DEVICE_ID`/`PERFORMANCE_DATA`/`ADVERTISING_DATA`).
Without a captured session it halts for a human rather than sending a doomed call.

---

## 6. Web dashboard **[verified]**

A browser form that composes `input.json`, validates it, and launches the
pipeline (`python -m asc_pipeline run`) as a background process. It is a thin
layer over section 5 — same contract, same validator, same command — but it is
now the **full operating surface**: configure credentials, save the Apple
session, import a console export, deploy, submit to review, watch runs, browse
history, resume a halted job by id, and self-update all happen in the browser,
no terminal required.

**Run it — the built-in launcher (recommended):**

```bash
asc-pipeline            # → http://localhost:8787  (runs setup checks, chdirs to ~/.asc-pipeline)
```

If it prints "not configured yet", either open the dashboard's **Configuration**
card and fill it in, or run `asc-pipeline setup` once.

**Run it from the repo (while editing the code):**

```bash
cd /path/to/Apps-store-connect-deployment-flow
uvicorn asc_pipeline.dashboard.server:app --port 8787            # add --reload for live edits
```

> The module path is `asc_pipeline.dashboard.server`, **not** `dashboard.server`
> — there is no top-level `dashboard` package. `uvicorn dashboard.server:app`
> fails with `ModuleNotFoundError`.

**Repo vs. installed — the one gotcha.** The `asc-pipeline` command runs whatever
is installed in site-packages, which can be an *older* build than your checkout.
To make `asc-pipeline` run your current code (and stay live on every future
edit), install editable once: `pip install -e .`. Otherwise launch from the repo
with `uvicorn` as above. Running the child pipeline is already pinned to the
server's own code, so a run never resolves a stale copy.

### The flow

**1 — Fill the form, or paste an existing input.** Every `input.json` section has
a field: app identity, concept, legal declarations, URLs, privacy, review
contact, release/availability/price, monetization, products, screenshots, deploy
options. Repeating blocks (features, IAPs, subscriptions, screenshot sets) are
add/remove rows. Format checks (version pattern, alpha-3 territories, `\d+\.\d{2}`
prices, http(s) URLs) run as you type.

To start from an existing file, paste it into the **Data Import** card's
`input.json` box and hit **Load into Form**. The confirmation names the app, the
count of values loaded, and the row counts — e.g. `67 values across 13 sections ·
5 features, 1 in-app purchase, 3 subscriptions, 5 screenshots`. Nothing is
validated or started at this point. **Export as JSON** prints what the form would
submit. To bring in an App Store Connect **console export** (a different schema),
paste it and use the console-import path (`POST /api/import-console`), which
converts it to a pipeline input and loads it into the form.

**2 — Validate.** Sends the composed document to `POST /api/validate`, which runs
it through the pipeline's own gate — `PipelineInput.model_validate` then
`validate_input()` from [asc_pipeline/input_validator.py](asc_pipeline/input_validator.py).
No validation logic is reimplemented in the dashboard, so a document that passes
here cannot be rejected at input by `asc-pipeline run`.

- **Pass** → a confirmation naming the app, how many values were checked, and
  both gates by name. Nothing is sent to Apple; no process starts.
- **Fail** → a list of the exact field paths and messages, and every failing
  input turns red in the form with the message beside it. Pydantic locations map
  to form fields including inside rows, so `products.subscriptions.0.price`
  highlights that row's price box. Schema errors short-circuit the semantic gate,
  exactly as the pipeline orders them — fix the schema errors and re-validate to
  see any semantic blocks (unconfirmed DSA, missing subscription Terms/Privacy
  URLs).

**3 — Validate & Deploy.** `POST /api/submit`, which:

1. **Re-validates server-side.** The browser is never trusted. Invalid → `422`,
   errors shown per-field, no Apple contact, no process.
2. **Asks App Store Connect where this app already is** — `assess_progress()`
   over the JWT API, the same call section 5 makes. Reports one of `FRESH` (no
   app record), `DEPLOY` (app exists, version editable), `SUBMIT` (version
   `READY_FOR_REVIEW`), `DONE`. On `DONE` it stops and says so — nothing is
   launched, because the version is already submitted or live. Skipped for dry
   runs, which never contact Apple.
3. **Writes the input and launches the pipeline** as a background process:
   `python -m asc_pipeline run --input runs/<run-id>-input.json <mode flags>`.

The confirmation shows the validation result, the ASC answer, the mode, the
**PID**, the run id, and the literal command executed.

**Mode** (selector next to the button) sets the flags:

| Mode | Flags | Does |
|---|---|---|
| **Full** (default) | `--submit` | validate → deploy → **submit to App Review**, no gate, no prompt |
| Deploy only | *(none)* | validate → deploy, stops at the manual submit gate |
| Dry run | `--dry-run` | manufacture + shape only, no Apple contact |

> ⚠️ **Full is the default.** One click takes an app from form to App Review
> submission. Pick **Dry run** first for anything you have not run before.

If a **Deploy only** run stops at the manual gate, you do **not** re-run Full to
submit it — that would re-manufacture and re-deploy. Open the run (from the
**Deployment history** panel if the page was reloaded) and use **Submit to App
Review** (`POST /api/runs/{id}/submit`), which submits the job the run already
deployed.

**4 — Watch the run.** The Deployment run panel polls `GET /api/runs/{id}` every
2s and shows the process state, PID, elapsed time, the command, and:

- **A seven-step stage tracker** — Input validated → ASC checked → ASO keywords
  harvested → Content manufactured → Submission stored → Deployed → Submitted to
  App Review. Each step lights only when the pipeline's own log line for it
  appears (`input valid:`, `App Store Connect:`, `agent4_aso: … keywords`,
  `manufacture ok:`, `submission stored:`, `deploy ok:`, `review submission
  created:`), so it reports what the process actually did.
- **Extracted failure lines** — on a non-zero exit the `HALT` / `BLOCKED` /
  `ERROR` lines are pulled out of the log into their own box. The exit code is
  named, not printed raw: `2` input blocked · `3` manufacture halt · `4` deploy
  not done · `5` error.
- **The live log tail** (last 300 lines), auto-scrolling unless you scroll up.

Every run leaves three files in `runs/` under the config home (`~/.asc-pipeline/runs/`
when started via `asc-pipeline`; the launch cwd otherwise): `<id>-input.json`
(exactly what was validated and passed to the pipeline), `<id>.log` (full
stdout+stderr), and `<id>-meta.json` (PID, mode, command, timestamps). The folder
is a local audit trail and is gitignored. The **Deployment history** panel lists
the 20 most recent from these files, so a run stays reachable across page reloads
and server restarts — open one to see its status, log, and the **Submit to App
Review** button when it applies.

### Prerequisite: have a live session before you deploy a NEW app

**This is the one thing to get right.** When an app record does not exist yet, the
pipeline needs an App Store Connect web session to create it (section 5). A
dashboard-launched run is headless and detached (**no stdin**), so the child is
run with `APPLE_SESSION_CAPTURE=0`: it will **not** open a browser on the server
host and **cannot** block on an interactive `Cookie:` prompt. It uses a session
you have already made available, or it halts cleanly with a message — never a
hang, never a hidden server-side popup.

So before deploying a **new** app, make one of these true:

- **Save a session through the dashboard (the native path).** In a browser
  already signed in to `appstoreconnect.apple.com`, copy the `Cookie` request
  header (DevTools → Network → any request to that host → Request Headers →
  Cookie) and paste it into the dashboard's **Save session** field
  (`POST /api/session`). The **Configuration** card shows whether the saved
  session is fresh.
- Or be signed in to `appstoreconnect.apple.com` in Chrome **on the server host** —
  the run reads that session non-interactively.
- Or point `APPLE_SESSION_STATE_PATH` in the config at a valid session file.

Apps that **already exist** need no session, and neither does `--dry-run`.

### Endpoints

| Endpoint | Does |
|---|---|
| `GET /` | the form |
| `GET /api/config` | health: configured?, ASC creds usable?, session fresh?, ASO on? (no secret values) |
| `POST /api/config` | `{values}` → write credentials to the config `.env`. **localhost only** (`403` over the network). |
| `POST /api/session` | `{cookie}` → save an ASC web session from a pasted Cookie header |
| `POST /api/validate` | `{input}` → `{ok, errors:[{field, message}]}`. Validation only; contacts nothing. |
| `POST /api/submit` | `{input, mode}` → re-validate, ASC check, launch. `422` invalid · `502` ASC credentials/lookup failed. |
| `POST /api/import-console` | `{document}` → convert an ASC console export to a pipeline input |
| `GET /api/runs/{id}` | process state, exit code, elapsed, log tail, produced listing |
| `POST /api/runs/{id}/submit` | create the App Review submission for the job that run deployed |
| `POST /api/runs/{id}/stop` | terminate a running deploy |
| `GET /api/runs` | the 20 most recent runs (the history panel) |
| `POST /api/update` | `pip install --upgrade` from the repo. **localhost only.** Restart the dashboard after. |

Interactive API docs are at `/docs` (FastAPI), useful for driving a deployment
without the form.

### Limits

- **No auth on the deploy surface.** Credential-write (`/api/config`) and
  `/api/update` are gated to localhost (`403` over the network), but
  `/api/submit` and `/api/runs/{id}/submit` are **not** — anyone who can reach the
  port can start a real deploy or submit to App Review. It binds `0.0.0.0`; put it
  behind `127.0.0.1`, a token, or a reverse proxy before exposing it.
- **A new-app deploy needs a session first.** The child cannot be prompted
  (`APPLE_SESSION_CAPTURE=0`); save one via **Save session** or sign in on the
  host — see the prerequisite above. It halts cleanly if none is available.
- **Server restart:** run metadata is on disk so history and the **Submit to App
  Review** action survive, and **Stop** still works via the recorded PID; only the
  in-memory `poll()` on the exit code falls back to a PID liveness check.

---

## Known gaps

| Gap | Effect | Where |
|---|---|---|
| Headless Iris SRP-6a / 2FA login **[PLANNED]** | App creation and phase-3 privacy both use a persisted `storageState` session. There is no headless SRP login yet, so the login itself is interactive — but on macOS the session is then captured automatically from your open Chrome ([execution/auth/chrome_session.py](asc_pipeline/execution/auth/chrome_session.py)), no manual copy step. Without a session, app creation halts for a human and the privacy phase is skipped. | [execution/auth/session.py](asc_pipeline/execution/auth/session.py) |
| **No build upload** — the hard boundary | This pipeline is metadata-only. No App Store Connect API can upload a compiled binary; a build comes from Xcode or Transporter. A metadata-only app cannot reach "Add for Review" until a build exists. | (out of scope) |
| Review contact needs a phone | `review.*` is pushed to `appStoreReviewDetail`, but Apple requires a phone number; `review.contact_phone` must be non-empty or the Contact Information section stays incomplete. | [execution/plan.py](asc_pipeline/execution/plan.py) |
| `app.user_access` not applied | Recorded from input but not sent at creation (Apple's create call has no such field); needs a separate roles step to take effect. | [execution/app_provision.py](asc_pipeline/execution/app_provision.py) |
| `app.name` sent unsanitised as the bundle ID name | Creating a **new** app registers the bundle ID with `app.name` verbatim as the bundleId `name` attribute. Apple restricts that attribute to letters, numbers and spaces, so a name containing `&`, `:`, `-` etc. fails the whole run with `ASC API 409: The attribute 'name' is invalid`. Observed across real runs: `'Cadenzo Tuner & Metronome'` and `'Cadenzo AI Tuner & Metronome'` were both rejected, while `'Trailyn Hike Tracker'` registered `201` — the `&` is the only difference. The app's *store* name is reconciled separately during deploy and is unaffected, so only the bundle-ID label needs stripping. | [execution/app_provision.py:85](asc_pipeline/execution/app_provision.py#L85) |
| Multi-worker claim/lease **[PLANNED]** | Single worker only. Needs `SELECT … FOR UPDATE SKIP LOCKED` + `worker_id`/`locked_until` lease, plus a rate limiter shared across workers | [execution/jobs.py](asc_pipeline/execution/jobs.py) |
| `_agent` does not catch `NvidiaError` | If one agent's LLM call fails at transport level, the other two agents' completed work is discarded | [generation/graph.py](asc_pipeline/generation/graph.py) |

The idempotent reconcile keeps correctness safe under a single worker, but the
claim/lease work must land before you run more than one.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `KeyError: 'ASC_ISSUER_ID'` on load | required var missing from `.env` | fill it; see [CONFIGURATION.md](CONFIGURATION.md) |
| `FileNotFoundError` from `validate_runtime()` | `ASC_P8_PATH` wrong | point at the real `AuthKey_*.p8` |
| `duration must be 1..1200` | `ASC_TOKEN_DURATION` over Apple's max | set ≤ 1200 |
| JWT rejected by Apple (401) | wrong `ASC_ISSUER_ID`, or key revoked | re-check Issuer ID in ASC → Users and Access → Integrations |
| `CircuitOpen` | every NVIDIA key rate-limited beyond the wait window | raise `NVIDIA_MAX_WAIT_SECONDS`, or add a key |
| Deploy slow, many `429`s from Apple | fan-out too wide for your account | lower `ASC_MAX_CONCURRENCY` |
| Job `FAILED` with an `AscApiError` `5xx` | Apple-side outage outlasted the retries | raise `ASC_MAX_RETRIES`, then resume — the job resumes at the failed phase |
| `ReconcileError: read-back mismatch` | Apple silently coerced or rejected a value | inspect the reported `(desired, actual)` pair; set `verify=True` on the reconcile call to force a full re-read |
| `ASC API 409: The attribute 'name' is invalid` | creating a new app: `app.name` contains a character Apple bars from a bundle-ID name (`&`, `:`, …) | use letters, numbers and spaces in `app.name` — see Known gaps |
| `PROVISION HALT: … app creation was skipped` **from the dashboard** | new app, and no session was available; the child runs with `APPLE_SESSION_CAPTURE=0`, so it cannot prompt | save a session via the dashboard's **Save session** field, or sign in to appstoreconnect.apple.com in Chrome on the host, then re-deploy — see [section 6](#6-web-dashboard-verified) |
| Dashboard: `ASC credentials not usable` on deploy | config `.env` missing/unreadable, or `ASC_P8_PATH` wrong | fill the **Configuration** card (or `asc-pipeline setup`); the card's health check shows what's wrong |
| `MANUFACTURE HALT: LLM call failed: … ReadTimeout` | the reasoning model took longer than the per-chunk read timeout to emit its first token | set `LLM_REQUEST_TIMEOUT=0` (default) — no read timeout, wait as long as the model needs; a positive value bounds it |
| `ModuleNotFoundError` from `uvicorn dashboard.server:app` | wrong module path — there is no top-level `dashboard` package | use `uvicorn asc_pipeline.dashboard.server:app --port 8787` |
| Dashboard still shows the **old** UI after `asc-pipeline update` | the running process holds the old code, and/or the version wasn't bumped so pip skipped the reinstall | bump `__version__`, land it on `main`, `asc-pipeline update`, then **restart** the dashboard; for local editing use `pip install -e .` |
| `python-dotenv could not parse statement starting at line N` | a malformed line in `.env` (usually an unquoted value containing `#` or spaces) | quote the value; the warning is harmless if the vars still load, but check `load_config().redacted()` |
