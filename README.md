# ASC Pipeline

Automated App Store Connect metadata generation and deployment. LLM agents
manufacture the listing, the pipeline deploys it through the ASC API and Iris,
and stops at App Review (UNDER REVIEW). Apple's review itself is out of scope.

## Prerequisites

- Python 3.11–3.13
- pip
- Git
- App Store Connect API key (.p8 file + Key ID + Issuer ID)
- NVIDIA NIM API key (from build.nvidia.com)

## Install

```bash
pip install git+https://github.com/krishdabhibeetonz-dotcom/Apps-store-connect-deployment-flow.git
```

Verify:

```bash
asc-pipeline --version
```

## Setup

Run once on a new machine. It asks for 4 values and writes config to `~/.asc-pipeline/`:

```bash
asc-pipeline setup
```

You will need:
- **ASC Key ID** — from `AuthKey_<KEYID>.p8` filename (App Store Connect > Users and Access > Integrations > Keys)
- **ASC Issuer ID** — shown above the keys table
- **Path to the .p8 file** — full path, e.g. `/home/you/AuthKey_ABC123.p8`
- **NVIDIA NIM API key(s)** — from build.nvidia.com (comma-separated for multiple keys)

Config lives at `~/.asc-pipeline/`:

```
~/.asc-pipeline/
├── .env              # all config (API keys, tuning knobs)
├── secrets/          # session state, Chrome key cache
├── output/           # manufactured submissions, ASO cache
├── runs/             # dashboard job logs
└── asc_jobs.db       # durable job store
```

## Run

Start the dashboard:

```bash
asc-pipeline
```

Opens at `http://localhost:8787`. Change port with `--port`:

```bash
asc-pipeline --port 9000
```

### CLI commands

```bash
asc-pipeline                              # start dashboard (default)
asc-pipeline setup                        # interactive config setup
asc-pipeline run --input file.json        # full pipeline (stops at submit gate)
asc-pipeline run --input file.json --dry-run  # manufacture only, no Apple contact
asc-pipeline submit --job <id> --wait     # submit to App Review
asc-pipeline validate-input --input file.json # check input without running
asc-pipeline update                       # pull latest version from GitHub
asc-pipeline --version                    # print version
```

## Update

Push changes to GitHub, then on any machine:

```bash
asc-pipeline update
```

Pulls the latest code. Config (`~/.asc-pipeline/`) is never touched by updates.

## Architecture

Two sections. Manufacture is LLM agents (no Apple writes). Deploy is durable
and phased — first mutating ASC call is Phase 2.

```
input.json
   │
   ▼  Input Validator (hard-block on missing legal/DSA)
   │
   ├──────────► PROVISION APP (concurrent with manufacture)
   │              find by bundle_id → reuse or create via Iris
   │
MANUFACTURE        LangGraph, 4 agents + 1 deterministic step
   │  Agent-1 Content     (LLM → listing fields → validate → repair)
   │  Agent-4 ASO         (live App Store SERP → ranked keywords)
   │  Agent-4a ASO Writer (LLM → title/subtitle/keywords to Apple caps)
   │  Agent-2 Privacy     (LLM temp 0 → Apple privacy data-type names)
   │  Field Normalizer    (no LLM — copyright/release/territories/price)
   │
   ▼  Submission
   │
DEPLOY         durable job, halt boundary between phases
   │  Phase 1  VALIDATE      offline: enums + limits
   │  Phase 2  PUSH-API      JWT (ES256); metadata, pricing, IAPs, screenshots
   │  Phase 3  PUSH-SESSION   Iris; App Privacy (delete → create → publish)
   ▼
   Submit gate → UNDER REVIEW → STOP
```

## What it can't do

**Upload a build** — that requires Xcode/Transporter. A metadata-only app
cannot reach App Review until a build exists.

## Tests

No credentials needed:

```bash
pip install pytest
pytest tests/ -q
```
