"""Deployment dashboard — a thin FastAPI layer over the existing pipeline.

Validation is never reimplemented here: /api/validate runs the input through the
SAME PipelineInput contract and validate_input() front gate the pipeline uses,
so the form can never accept something run_pipeline.py would reject.

/api/submit re-validates, asks App Store Connect where the app already is
(assess_progress, over the JWT API), then writes the input.json and launches
run_pipeline.py as a background process. /api/runs/{id} reports its status.

Start with `asc-pipeline dashboard`, or a raw `uvicorn
asc_pipeline.dashboard.server:app` from anywhere — every path below is anchored
to config.APP_HOME, so the launch directory does not affect what this reads.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from fastapi import FastAPI
from fastapi.requests import Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ValidationError

from ..config import (APP_HOME, NVIDIA_DEFAULT_URL, OUTPUT_DIR, endpoint_problem,
                      is_url, load_config, redact_key_like)
from ..console_importer import import_console_document
from ..execution.auth.session import SessionAuth, write_session_from_cookie_header
from ..execution.jobs import JobStore
from ..halt import ConsoleImportError, InputBlocked
from ..input_validator import validate_input
from ..orchestrator import (
    PipelineHalt,
    assess_progress,
    build_asc_client,
    session_freshness,
    session_state_path,
    submit_stage,
)
from ..raw_input import PipelineInput

log = logging.getLogger(__name__)

PKG_DIR = Path(__file__).resolve().parent
# Directory that CONTAINS the asc_pipeline package the server is running from.
# The child is spawned with cwd=APP_HOME (the config home, ~/.asc-pipeline), which has
# no asc_pipeline/ on it, so a bare `python -m asc_pipeline` would resolve to
# whatever copy is installed in site-packages — which can be an OLDER build than
# the server itself. Pinning this on the child's PYTHONPATH guarantees the run
# subprocess executes the SAME code as the dashboard, so a flag the server passes
# (e.g. --submit) is never rejected by a stale installed copy.
PKG_ROOT = str(PKG_DIR.parent.parent)
# Imported, never recomputed and never Path.cwd(). This used to be the launch
# directory, so a dashboard started anywhere but ~/.asc-pipeline read a different
# .env, runs/ and output/ than the pipeline wrote — the history looked empty and
# finished submissions looked missing, though both were on disk the whole time.
# config.APP_HOME is the single definition; see the note there.
RUNS_DIR = APP_HOME / "runs"
RUNS_DIR.mkdir(exist_ok=True)

app = FastAPI(title="ASC Deployment Dashboard")
app.mount("/static", StaticFiles(directory=PKG_DIR / "static"), name="static")
templates = Jinja2Templates(directory=PKG_DIR / "templates")

# In-memory registry of launched pipeline processes; metadata is also persisted
# next to each run's input/log files so a server restart still shows history.
RUNS: dict[str, dict] = {}


def _active_run_for_target(*, bundle_id: str | None = None, version: str | None = None,
                           job_id: str | None = None) -> dict | None:
    """A still-running launch that targets the SAME deployment, or None. Two
    processes on one app+version (a deploy and a resume, or two of either) would
    write the same sqlite job row and race the App-ID/product creates. Deploy runs
    record bundle_id+version; resume runs record job_id (deploy:bundle:version:
    platform) — this matches across both shapes so the guard is symmetric."""
    prefix = f"deploy:{bundle_id}:{version}:" if bundle_id and version else None
    for r in RUNS.values():
        p = r.get("proc")
        if p is None or p.poll() is not None:
            continue
        if job_id and r.get("job_id") == job_id:
            return r
        if bundle_id and version and (
                (r.get("bundle_id") == bundle_id and r.get("version") == version)
                or (r.get("job_id") or "").startswith(prefix)):
            return r
    return None

MODE_FLAGS = {
    "deploy": [],                 # deploy, stop at the manual submit gate
    "dry-run": ["--dry-run"],     # manufacture + shape only, no Apple contact
    "full": ["--submit"],         # deploy + auto-submit to App Review
}

ENV_PATH = APP_HOME / ".env"                       # the running config the pipeline loads
ENV_EXAMPLE = PKG_DIR.parent / ".env.example" # bundled template, same one `setup` uses

# The credentials `asc-pipeline setup` collects, plus the optional Apple ID used
# only for session capture. Same keys, so the dashboard writes the identical .env
# the CLI setup would.
CONFIG_FIELDS = [
    ("ASC_KEY_ID", "ASC Key ID", False),
    ("ASC_ISSUER_ID", "ASC Issuer ID", True),
    ("ASC_P8_PATH", "Absolute path to your AuthKey .p8 file", False),
    # The endpoint sits WITH the key, deliberately. It is what decides the
    # provider, and it was previously settable nowhere in this UI — so switching
    # provider meant hand-editing a file, and the natural file to edit (the one in
    # the repo) is not the one the pipeline reads. A key and the endpoint it
    # authenticates against are one decision and must be editable in one place.
    # The key and the endpoint it authenticates against are one decision, so both
    # live here. A key settable nowhere in this UI means hand-editing a file, and
    # the natural file to edit is not the one the pipeline reads.
    ("NVIDIA_BASE_URL", "LLM endpoint (defaults to https://integrate.api.nvidia.com/v1)", False),
    ("NVIDIA_API_KEY", "LLM API key — every agent runs on it", True),
    ("APPLE_ID", "Apple ID email (optional — only for session capture)", False),
]

# Pipeline tuning knobs the dashboard may write, and how each one parses. Labels
# and help text live in the template; this map is the trust boundary. A value
# that fails to parse here is never written, because a bad number in .env does
# not fail now — it fails at load_config() on every future run, including runs
# launched from the CLI, and the operator would have no idea why.
TUNING_FIELDS = {
    "NVIDIA_MODEL": "str",
    "NVIDIA_RPM": "int",
    "LLM_TEMPERATURE_CONTENT": "float",
    "LLM_TEMPERATURE_PRIVACY": "float",
    "LLM_REQUEST_TIMEOUT": "float",
    "LLM_MAX_TOKENS": "int",
    "LLM_MAX_ATTEMPTS": "int",
    "ASC_MAX_CONCURRENCY": "int",
    "DEPLOY_MAX_ATTEMPTS_PER_PHASE": "int",
    "POLL_INTERVAL_SECONDS": "int",
    "POLL_TIMEOUT_SECONDS": "int",
}

# Knobs where 0 is not "unlimited" but a footgun: a 0 semaphore never admits a
# request, 0 attempts never runs the phase, a 0s poll interval is a busy loop.
_TUNING_MIN_ONE = {
    "LLM_MAX_ATTEMPTS", "NVIDIA_RPM", "ASC_MAX_CONCURRENCY",
    "DEPLOY_MAX_ATTEMPTS_PER_PHASE", "POLL_INTERVAL_SECONDS",
    "POLL_TIMEOUT_SECONDS",
}


# Text knobs that may not be blanked. config.load_config REQUIRES PERPLEXITY_PRESET —
# the preset IS the model decision, and it must come from .env and nowhere else — so
# an empty box here would write a .env that fails on every future run, CLI included,
# with nothing on this page having said so. Same reasoning as the numeric checks.
# NVIDIA_MODEL is the whole model choice for every agent, and config.load_config
# REQUIRES it, so blanking it here would write a .env that fails on every future
# run, CLI included, with nothing on this page having said so.
_TUNING_REQUIRED_TEXT = {"NVIDIA_MODEL"}


def tuning_errors(vals: dict[str, str]) -> list[str]:
    """Per-knob errors, checked BEFORE anything is written to .env."""
    errs = []
    for key in _TUNING_REQUIRED_TEXT:
        if key in vals and not vals[key].strip():
            errs.append(f"{key}: required — it is the whole model choice on its side "
                        f"of the run and has no default")
    for key, kind in TUNING_FIELDS.items():
        if key not in vals or kind == "str":
            continue
        raw = vals[key]
        if kind == "bool":
            if raw not in ("0", "1"):
                errs.append(f"{key}: expected 0 or 1, got {raw!r}")
            continue
        try:
            num = float(raw) if kind == "float" else int(raw)
        except ValueError:
            want = "a number" if kind == "float" else "a whole number"
            errs.append(f"{key}: expected {want}, got {raw!r}")
            continue
        # Both providers reject a temperature outside 0..2 with a 400, which the
        # operator would only see minutes into a run. The <input max> in the
        # template is a hint; this is the check.
        if key.startswith("LLM_TEMPERATURE_") and not 0.0 <= num <= 2.0:
            errs.append(f"{key}: must be between 0 and 2, got {raw}")
        elif key in _TUNING_MIN_ONE:
            if num < 1:
                errs.append(f"{key}: must be at least 1, got {raw}")
        elif num < 0:
            errs.append(f"{key}: cannot be negative, got {raw}")
    return errs


def credential_errors(vals: dict[str, str]) -> list[str]:
    """Refuse an endpoint/key swap at the box where it is made.

    The two pairs sit next to each other in the form, and a key pasted into an
    endpoint costs a full run: every request fails on a URL with no scheme, and
    the value ends up in logs. Checked before anything is written, like every
    other value on this page.
    """
    errs = []
    for url_key, default in (("NVIDIA_BASE_URL", NVIDIA_DEFAULT_URL),):
        if url_key in vals:
            problem = endpoint_problem(vals[url_key], url_key, default)
            if problem:
                errs.append(problem)
    for key_key, url_key in (("NVIDIA_API_KEY", "NVIDIA_BASE_URL"),):
        if key_key in vals and is_url(vals[key_key]):
            errs.append(f"{key_key} holds a URL, not a key — that value belongs in {url_key}.")
    return errs


def _is_local(request: Request) -> bool:
    """Credential-writing and self-update are refused from anything but the host
    running the dashboard. The server binds 0.0.0.0 with no auth, so writing keys
    or running pip over the network must never be possible; deploy operations stay
    reachable remotely, these two do not."""
    host = request.client.host if request.client else ""
    return host in {"127.0.0.1", "::1", "localhost"}


def _freshness(cfg) -> tuple[bool, str | None]:
    try:
        return session_freshness(SessionAuth(cfg.apple_id, session_state_path(cfg)))
    except Exception as e:                    # never let a session probe 500 the page
        return False, str(e)


def _set_key(content: str, key: str, val: str) -> str:
    """Replace KEY=... in place, or append it if absent. The replacement is a
    lambda, not an f-string: re.sub processes backslashes in the replacement, so
    a value containing one (a path, a key) would be mangled or raise."""
    content, n = re.subn(rf"^{re.escape(key)}=.*$", lambda _m: f"{key}={val}",
                         content, flags=re.MULTILINE)
    return content if n else content + f"\n{key}={val}\n"


def _write_env(values: dict[str, str]) -> None:
    """Update ~/.asc-pipeline/.env, substituting ONLY the provided keys.

    Merges into the existing file when there is one. That is what makes partial
    saves safe: saving a tuning knob must not reset the credentials, and saving
    the credentials must not reset the tuning back to template defaults. Falls
    back to the bundled template on first write — the exact logic of
    `asc-pipeline setup`, so both entry points produce the same file. Any key the
    base lacks is appended, so a value can never be silently dropped.
    """
    fresh = not ENV_PATH.is_file()
    if not fresh:
        content = ENV_PATH.read_text()
    elif ENV_EXAMPLE.is_file():
        content = ENV_EXAMPLE.read_text()
    else:
        content = ""
    for key, val in values.items():
        content = _set_key(content, key, val)
    if fresh:
        # Machine-local paths, pinned once at creation. Never rewritten on a
        # later save — the operator may have pointed them somewhere else.
        content = _set_key(content, "JOB_DB_PATH", str(APP_HOME / "asc_jobs.db"))
    ENV_PATH.write_text(content)
    # No os.environ refresh needed: load_config reads the FILE on every call and
    # lets it win, so the next /api/config already reflects this write. The
    # override-reload that used to live here was a workaround for load_config
    # pinning its first read into os.environ; that cause is fixed in config.py.


def field_errors(raw: dict) -> list[dict]:
    """Per-field errors from the pipeline's own contract, in form-addressable
    dotted paths ("app.bundle_id", "products.subscriptions.0.price")."""
    try:
        PipelineInput.model_validate(raw)
    except ValidationError as e:
        return [
            {"field": ".".join(str(p) for p in err["loc"]), "message": err["msg"]}
            for err in e.errors()
        ]
    try:
        validate_input(raw)   # semantic hard-blocks: DSA, subscription URLs, ...
    except InputBlocked as e:
        return [{"field": f.field, "message": f.message} for f in e.findings]
    return []


class SubmitBody(BaseModel):
    input: dict
    mode: str = "deploy"


def _asset_version() -> str:
    """Change whenever app.js or app.css changes, so the browser cannot serve a
    stale copy.

    StaticFiles sends ETag and Last-Modified but no Cache-Control, which lets a
    browser heuristically reuse a cached script WITHOUT revalidating. That is not
    theoretical: it is why a dashboard already open in a tab kept running the old
    app.js after the file on disk changed, so a fix that was live on the server
    was invisible in the browser. Stat'd per request, so `uvicorn --reload`
    development picks up an edit on the next refresh.
    """
    stamp = 0.0
    for name in ("app.js", "app.css"):
        try:
            stamp = max(stamp, (PKG_DIR / "static" / name).stat().st_mtime)
        except OSError:
            pass
    return str(int(stamp))


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request, "index.html",
                                      {"asset_v": _asset_version()})


@app.post("/api/validate")
async def api_validate(body: SubmitBody):
    errors = field_errors(body.input)
    return {"ok": not errors, "errors": errors}


@app.post("/api/submit")
async def api_submit(body: SubmitBody):
    if body.mode not in MODE_FLAGS:
        return JSONResponse({"ok": False, "errors": [
            {"field": "", "message": f"unknown mode {body.mode!r}"}]}, status_code=400)

    # 1. Re-validate server-side — the browser is never trusted.
    errors = field_errors(body.input)
    if errors:
        return JSONResponse({"ok": False, "stage": "validation", "errors": errors},
                            status_code=422)
    pi = PipelineInput.model_validate(body.input)

    # 1a. Remember the operator's contact + privacy-policy URL for the next app.
    _remember_defaults(body.input)

    # 1b. Refuse a second concurrent launch on the same app+version — another
    #     deploy OR a resume of the same job. Two processes racing on one bundle is
    #     how the App-ID / product 409 (both trying to create) happens. Only covers
    #     runs this server launched and still tracks — enough for the real case (a
    #     second browser tab / double-click, or a resume kicked off mid-deploy).
    conflict = _active_run_for_target(bundle_id=pi.app.bundle_id,
                                      version=pi.app.version_string)
    if conflict is not None:
        return JSONResponse({"ok": False, "stage": "duplicate", "errors": [
            {"field": "", "message":
             f"a run for {pi.app.bundle_id} v{pi.app.version_string} is already "
             f"active (run {conflict['run_id']}). Wait for it to finish or stop it "
             f"first."}]},
            status_code=409)

    # 2. Ask App Store Connect where this app/version already is (JWT API).
    #    Dry runs never contact Apple, so they skip the check too.
    asc_info = None
    if body.mode != "dry-run":
        try:
            cfg = load_config(APP_HOME / ".env")
            cfg.validate_runtime()
        except Exception as e:
            return JSONResponse({"ok": False, "stage": "asc-config", "errors": [
                {"field": "", "message": f"ASC credentials not usable: {e}"}]},
                status_code=502)
        asc = build_asc_client(cfg)
        try:
            progress = await assess_progress(
                asc, pi.app.bundle_id, pi.app.platform, pi.app.version_string)
        except Exception as e:
            return JSONResponse({"ok": False, "stage": "asc-check", "errors": [
                {"field": "", "message": f"App Store Connect check failed: {e}"}]},
                status_code=502)
        finally:
            await asc.aclose()
        asc_info = {"entry": progress.entry, "app_id": progress.app_id,
                    "state": progress.state, "description": progress.describe()}
        if progress.entry == "DONE":
            return {"ok": True, "validated": True, "asc": asc_info, "started": False,
                    "message": "This version is already submitted / live — nothing to deploy."}

    # 3. Persist the validated input and launch the pipeline in the background.
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    input_path = RUNS_DIR / f"{run_id}-input.json"
    log_path = RUNS_DIR / f"{run_id}.log"
    input_path.write_text(json.dumps(body.input, indent=2, ensure_ascii=False) + "\n")

    cmd = [sys.executable, "-m", "asc_pipeline", "run",
           "--input", str(input_path)] + MODE_FLAGS[body.mode]
    env = _child_env()
    # A dashboard run is headless and detached (stdin closed). Forbid the child's
    # server-side session capture: with it on, a deploy that needs an ASC web
    # session would open a Chrome window ON THE SERVER (invisible to the operator)
    # or block on an interactive cookie prompt that can never be answered. With it
    # off, the child uses the session the operator saved via /api/session, or halts
    # with a clear "no usable session" message. Deterministic, never blocking.
    env["APPLE_SESSION_CAPTURE"] = "0"
    log_f = open(log_path, "w")
    proc = subprocess.Popen(cmd, cwd=str(APP_HOME), env=env, stdout=log_f,
                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    meta = {"run_id": run_id, "pid": proc.pid, "mode": body.mode,
            "bundle_id": pi.app.bundle_id, "version": pi.app.version_string,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "started_ts": time.time(), "cmd": " ".join(cmd),
            "input": str(input_path), "log": str(log_path)}
    (RUNS_DIR / f"{run_id}-meta.json").write_text(json.dumps(meta, indent=2))
    RUNS[run_id] = {**meta, "proc": proc}

    return {"ok": True, "validated": True, "asc": asc_info, "started": True,
            "run_id": run_id, "pid": proc.pid, "cmd": " ".join(cmd),
            "mode": body.mode, "bundle_id": pi.app.bundle_id,
            "version": pi.app.version_string, "log": str(log_path),
            "message": "Data validated — deployment flow started."}


# run_pipeline.py exit codes (its module docstring is the source of truth).
_EXIT_LABEL = {0: "completed", 2: "input blocked", 3: "manufacture halt",
               4: "deploy not done", 5: "error"}


@app.get("/api/runs/{run_id}")
async def api_run_status(run_id: str):
    run = RUNS.get(run_id)
    meta_path = RUNS_DIR / f"{run_id}-meta.json"
    if run is None and not meta_path.is_file():
        return JSONResponse({"ok": False, "message": "unknown run"}, status_code=404)
    meta = {k: v for k, v in (run or json.loads(meta_path.read_text())).items()
            if k != "proc"}

    if run is not None:
        code = run["proc"].poll()
    else:  # server restarted; the process is no longer ours to poll
        code = None if _pid_alive(meta.get("pid")) else -1

    status = "running" if code is None else \
        f"finished: {_EXIT_LABEL.get(code, f'exit {code}')}"
    log_path = Path(meta["log"])
    tail = ""
    if log_path.is_file():
        tail = "\n".join(log_path.read_text(errors="replace").splitlines()[-300:])
    elapsed = int(time.time() - meta["started_ts"]) if meta.get("started_ts") else None
    return {"ok": True, "run": meta, "running": code is None,
            "exit_code": code, "status": status, "log_tail": tail,
            "elapsed_s": elapsed, "listing": manufactured_listing(meta)}


@app.post("/api/runs/{run_id}/stop")
async def api_stop_run(run_id: str):
    run = RUNS.get(run_id)
    if run is not None:
        proc = run.get("proc")
        if proc is None or proc.poll() is not None:
            return {"ok": True, "message": "already finished", "stopped": False}
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        return {"ok": True, "message": "deployment stopped", "stopped": True}

    # Server restarted since launch: the Popen handle is gone, but the pid we
    # persisted in the run's meta may still be running. Signal it directly so a
    # run started before the restart is still stoppable from the dashboard.
    meta_path = RUNS_DIR / f"{run_id}-meta.json"
    if not meta_path.is_file():
        return JSONResponse({"ok": False, "message": "unknown or expired run"},
                            status_code=404)
    pid = json.loads(meta_path.read_text()).get("pid")
    if not _pid_alive(pid):
        return {"ok": True, "message": "already finished", "stopped": False}
    try:
        # ponytail: signals by pid; a recycled pid in the restart window is
        # theoretically possible. Acceptable — same trust _pid_alive already places.
        os.kill(pid, signal.SIGTERM)
    except OSError as e:
        return JSONResponse({"ok": False, "message": f"could not stop pid {pid}: {e}"},
                            status_code=500)
    return {"ok": True, "message": "deployment stopped (by pid)", "stopped": True}


# ---------------------------------------------------------------------------
# operations that used to require the CLI or the server's desktop, now here so
# the dashboard is the sole control surface: config/health, Apple session,
# submit-a-deployed-job, console import, self-update.
# ---------------------------------------------------------------------------

@app.get("/api/config")
async def api_config():
    """Read-only health: is the tool configured, are the ASC credentials usable,
    is the Apple web-session fresh. Safe to expose — no secret values,
    only presence/validity."""
    out = {"configured": ENV_PATH.is_file(), "env_path": str(ENV_PATH),
           "fields": [{"key": k, "label": lbl, "secret": sec}
                      for k, lbl, sec in CONFIG_FIELDS]}
    try:
        cfg = load_config(ENV_PATH)
    except Exception as e:
        out.update({"ok": False, "message": str(e)})
        return out
    fresh, reason = _freshness(cfg)
    out.update({
        "ok": True,
        "asc_key_id": cfg.asc_key_id,
        "asc_p8_path": cfg.asc_p8_path,
        "asc_p8_exists": Path(cfg.asc_p8_path).is_file(),
        "apple_id": cfg.apple_id or "",
        "nvidia_base_url": redact_key_like(cfg.nvidia_base_url),
        "nvidia_model": cfg.nvidia_model,
        "nvidia_key_fingerprint": cfg.nvidia_key_fingerprint(),
        # Loadable but unworkable config (e.g. a key that cannot authenticate
        # against the configured endpoint). Same Config.config_warnings() the CLI
        # logs at startup, so the page and the terminal never disagree.
        "warnings": cfg.config_warnings(),
        "session_fresh": fresh,
        "session_reason": reason,
        # Current effective values, so the form shows what is actually in force
        # rather than blank boxes. Attribute names are the keys lowercased.
        "tuning": {k: getattr(cfg, k.lower(), None) for k in TUNING_FIELDS},
    })
    return out


class ConfigBody(BaseModel):
    values: dict


# ---- Operator defaults: contact info + privacy policy URL ------------------
# The review contact and the privacy-policy URL are the same for every app this
# operator ships, but they live in each app's input (not in .env, which is
# credentials/tuning). So they are remembered here: the last non-empty values a
# deploy supplied are written to defaults.json and pre-filled into the next
# form. Entering new values on a later deploy overwrites the remembered set.
DEFAULTS_PATH = APP_HOME / "defaults.json"
_DEFAULT_MAP = {
    "review.contact_first_name": ("review", "contact_first_name"),
    "review.contact_last_name": ("review", "contact_last_name"),
    "review.contact_email": ("review", "contact_email"),
    "review.contact_phone": ("review", "contact_phone"),
    "urls.privacy_policy_url": ("urls", "privacy_policy_url"),
}


def _load_defaults() -> dict:
    try:
        d = json.loads(DEFAULTS_PATH.read_text())
        return {k: v for k, v in d.items() if k in _DEFAULT_MAP and isinstance(v, str)}
    except (OSError, ValueError):
        return {}


def _remember_defaults(inp: dict) -> None:
    """Persist the contact + privacy-policy fields this input supplied, so the
    next form pre-fills them. Only a non-empty value overwrites a stored one, so
    a deploy that leaves a field blank keeps the previously remembered value."""
    cur = _load_defaults()
    changed = False
    for flat, (sec, key) in _DEFAULT_MAP.items():
        v = (inp.get(sec) or {}).get(key)
        if isinstance(v, str) and v.strip():
            if cur.get(flat) != v.strip():
                cur[flat] = v.strip()
                changed = True
    if changed:
        try:
            DEFAULTS_PATH.write_text(json.dumps(cur, indent=2) + "\n")
        except OSError:
            pass


@app.get("/api/defaults")
async def api_defaults():
    """The remembered contact + privacy-policy values, keyed by form data-field
    so the client can pre-fill directly. Empty object if nothing saved yet."""
    return {"ok": True, "defaults": _load_defaults()}


@app.post("/api/config")
async def api_write_config(body: ConfigBody, request: Request):
    if not _is_local(request):
        return JSONResponse({"ok": False, "message":
            "Credentials can only be set from the machine running the dashboard "
            "(localhost), never over the network."}, status_code=403)
    allowed = {f[0] for f in CONFIG_FIELDS} | set(TUNING_FIELDS)
    vals = {k: str(v).strip() for k, v in body.values.items()
            if k in allowed and str(v).strip()}
    # Credentials are only mandatory when there is no .env yet. Once one exists,
    # an omitted key means "leave it alone" — that is what lets the operator save
    # a timeout without retyping secrets the form never shows back.
    if not ENV_PATH.is_file():
        # Both providers are on manufacture's critical path — a run with only one
        # of them halts at the first call of the other — so a first save must
        # carry both keys, and the model choice each side is required to state.
        required = ["ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_P8_PATH",
                    "NVIDIA_API_KEY", "NVIDIA_MODEL"]
        missing = [k for k in required if not vals.get(k)]
        if missing:
            return JSONResponse({"ok": False, "message": f"missing required: {', '.join(missing)}"},
                                status_code=422)
    errs = credential_errors(vals) + tuning_errors(vals)
    if errs:
        return JSONResponse({"ok": False, "message": "; ".join(errs)}, status_code=422)
    _write_env(vals)
    try:
        load_config(ENV_PATH).validate_runtime()   # e.g. the .p8 must exist
    except Exception as e:
        return {"ok": True, "written": str(ENV_PATH), "warning": str(e)}
    return {"ok": True, "written": str(ENV_PATH),
            "message": "Configuration saved. Applies to the next run you launch."}


UPLOADS_DIR = APP_HOME / "uploads"

# Accept only real images, decided by the file's own magic bytes — never by the
# client-supplied name, which is used only as a response label and never for the
# on-disk path (so "../.env" and friends can't traverse anywhere).
_IMG_SIGS = ((b"\x89PNG\r\n\x1a\n", ".png"), (b"\xff\xd8\xff", ".jpg"))
_MAX_UPLOAD_BYTES = 25 * 1024 * 1024   # 25 MB per file — generous for an App Store shot
_MAX_UPLOAD_FILES = 20                 # per request — Apple caps a display type at 10
_MAX_UPLOAD_TOTAL = 200 * 1024 * 1024  # 200 MB per request — bounds a disk-fill attempt


class ScreenshotItem(BaseModel):
    name: str = ""
    b64: str


class ScreenshotsBody(BaseModel):
    items: list[ScreenshotItem]


def _image_ext(raw: bytes) -> str | None:
    for sig, ext in _IMG_SIGS:
        if raw.startswith(sig):
            return ext
    return None


@app.post("/api/screenshots")
async def api_screenshots(body: ScreenshotsBody, request: Request):
    """Save browser-uploaded screenshots to disk and return their absolute paths.
    Lets an operator pick images from their own machine instead of typing a
    server-side file path. The deploy phase reads exactly these paths (open()),
    so nothing downstream changes. The on-disk name is generated here.

    Same-machine only: this writes files to the server's disk, so a network
    caller must not be able to fill it. Count/total caps bound each request too."""
    if not _is_local(request):
        return JSONResponse({"ok": False, "message":
            "Screenshot upload is only allowed from the machine running the "
            "dashboard."}, status_code=403)
    if len(body.items) > _MAX_UPLOAD_FILES:
        return JSONResponse({"ok": False, "message":
            f"too many files in one request ({len(body.items)} > {_MAX_UPLOAD_FILES})"},
            status_code=422)
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    saved, errors, total = [], [], 0
    for it in body.items:
        try:
            raw = base64.b64decode(it.b64, validate=True)
        except Exception:
            errors.append({"name": it.name, "message": "not valid base64"})
            continue
        if len(raw) > _MAX_UPLOAD_BYTES:
            errors.append({"name": it.name,
                           "message": f"too large ({len(raw) // 1024 // 1024} MB > 25 MB)"})
            continue
        total += len(raw)
        if total > _MAX_UPLOAD_TOTAL:
            errors.append({"name": it.name, "message":
                           "request exceeds the 200 MB total upload limit"})
            break
        ext = _image_ext(raw)
        if ext is None:
            errors.append({"name": it.name, "message": "not a PNG or JPEG image"})
            continue
        path = (UPLOADS_DIR / f"{uuid.uuid4().hex}{ext}").resolve()
        path.write_bytes(raw)
        saved.append({"name": it.name or path.name, "path": str(path)})
    return {"ok": not errors, "files": saved, "errors": errors}


class SessionBody(BaseModel):
    cookie: str


@app.post("/api/session")
async def api_session(body: SessionBody, request: Request):
    """Save an App Store Connect web session from a pasted Cookie header — the
    dashboard equivalent of the CLI's interactive cookie paste, so creating a
    brand-new app no longer needs a terminal on the server host.

    Same-machine only: the cookie header is live ASC auth material and it is
    written to the server's session file, so a network caller must not be able to
    plant or replace it."""
    if not _is_local(request):
        return JSONResponse({"ok": False, "message":
            "Saving an ASC session is only allowed from the machine running the "
            "dashboard."}, status_code=403)
    header = body.cookie.strip()
    if not header:
        return JSONResponse({"ok": False, "message": "empty Cookie header"}, status_code=422)
    try:
        cfg = load_config(ENV_PATH)
    except Exception as e:
        return JSONResponse({"ok": False, "message": f"not configured: {e}"}, status_code=502)
    path = Path(session_state_path(cfg))
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        n = write_session_from_cookie_header(header, path)
    except Exception as e:
        return JSONResponse({"ok": False, "message":
            f"could not read that Cookie header: {e}"}, status_code=422)
    fresh, reason = _freshness(cfg)
    return {"ok": True, "cookies": n, "session_fresh": fresh, "session_reason": reason,
            "message": f"Session saved ({n} cookies)."}


_JOB_RE = re.compile(r"deploy ok: job=(\S+)")


@app.post("/api/runs/{run_id}/submit")
async def api_submit_run(run_id: str):
    """Create the App Review submission for a run that deployed but stopped at the
    manual gate — the real 'submit', instead of re-running Full (which would
    re-manufacture and re-deploy). The job id is read from the run's own log."""
    meta_path = RUNS_DIR / f"{run_id}-meta.json"
    run = RUNS.get(run_id)
    if run is None and not meta_path.is_file():
        return JSONResponse({"ok": False, "message": "unknown run"}, status_code=404)
    meta = {k: v for k, v in (run or json.loads(meta_path.read_text())).items() if k != "proc"}
    log_path = Path(meta["log"])
    log_text = log_path.read_text(errors="replace") if log_path.is_file() else ""
    if "review submission created:" in log_text:
        return {"ok": True, "already": True,
                "message": "This run was already submitted to App Review."}
    m = _JOB_RE.search(log_text)
    if not m:
        return JSONResponse({"ok": False, "message":
            "This run has no deployed job to submit — the deploy must finish first "
            "(no 'deploy ok: job=…' in its log)."}, status_code=409)
    job_id = m.group(1)
    try:
        cfg = load_config(ENV_PATH)
        cfg.validate_runtime()
    except Exception as e:
        return JSONResponse({"ok": False, "stage": "asc-config",
            "message": f"ASC credentials not usable: {e}"}, status_code=502)
    job = JobStore(cfg.job_db_path).get(job_id)
    if job is None:
        return JSONResponse({"ok": False, "message":
            f"job {job_id} not found in the job store"}, status_code=404)
    asc = build_asc_client(cfg)
    try:
        submission_id, state = await submit_stage(
            asc, job, wait=True,
            interval=cfg.poll_interval_seconds, timeout=cfg.poll_timeout_seconds)
    except PipelineHalt as e:
        return JSONResponse({"ok": False, "stage": "submit", "message": str(e)},
                            status_code=502)
    except Exception as e:
        return JSONResponse({"ok": False, "stage": "submit", "message": str(e)},
                            status_code=502)
    finally:
        await asc.aclose()
    return {"ok": True, "submission_id": submission_id, "state": state, "job_id": job_id,
            "message": "Submitted to App Review."}


class ConsoleBody(BaseModel):
    document: dict


@app.post("/api/import-console")
async def api_import_console(body: ConsoleBody):
    """Convert an App Store Connect console export into a pipeline input the form
    can load — the CLI's import-console, exposed so console exports have a way in."""
    try:
        pi, report = import_console_document(body.document)
    except InputBlocked as e:
        return JSONResponse({"ok": False,
            "errors": [{"field": f.field, "message": f.message} for f in e.findings]},
            status_code=422)
    except ConsoleImportError as e:
        return JSONResponse({"ok": False,
            "errors": [{"field": "", "message": p} for p in e.problems]}, status_code=422)
    except Exception as e:
        return JSONResponse({"ok": False,
            "errors": [{"field": "", "message": f"not a valid console export: {e}"}]},
            status_code=422)
    return {"ok": True, "input": pi.model_dump(),
            "report": [{"section": c.section, "field": c.field,
                        "status": c.status, "detail": c.detail} for c in report]}


@app.post("/api/update")
async def api_update(request: Request):
    if not _is_local(request):
        return JSONResponse({"ok": False, "message":
            "Update can only be triggered from the machine running the dashboard."},
            status_code=403)
    from ..__main__ import _REPO
    from .. import __version__
    result = subprocess.run([sys.executable, "-m", "pip", "install", "--upgrade", _REPO],
                            capture_output=True, text=True)
    if result.returncode != 0:
        return JSONResponse({"ok": False, "message": result.stderr.strip()[-2000:]},
                            status_code=500)
    from importlib.metadata import version as pkg_version
    new = pkg_version("asc-pipeline")
    return {"ok": True, "was": __version__, "now": new,
            "message": (f"Already on the latest ({new})." if new == __version__
                        else f"Updated {__version__} → {new}. Restart the dashboard to run it.")}


def manufactured_listing(meta: dict) -> dict | None:
    """The three App Store fields the run actually produced, read from the
    submission JSON run_pipeline.py writes to output/.

    Read, not recomputed — same rule as validation. These are the fields Agent-1
    decides, and the operator has no other way to see what it chose short of
    opening the file or reading the log. Byte counts are included because keywords
    is capped in UTF-8 BYTES, not characters, and an accented term costs two.
    """
    bundle, version = meta.get("bundle_id"), meta.get("version")
    if not (bundle and version):
        return None
    path = OUTPUT_DIR / f"{bundle}-{version}.json"
    try:
        listing = json.loads(path.read_text())["listings"][0]
    except (OSError, ValueError, KeyError, IndexError):
        return None                      # not manufactured yet, or a shape we do not own
    return {f: {"text": listing.get(f, ""),
                "chars": len(listing.get(f, "")),
                "bytes": len(listing.get(f, "").encode("utf-8"))}
            for f in ("name", "subtitle", "keywords")}


_RUNS_SHOWN = 20


@app.get("/api/runs")
async def api_runs():
    """Newest first BY START TIME, not by filename.

    A resume run's id is "resume-<stamp>" while a deploy's is a bare "<stamp>",
    and 'r' sorts above '2' — so a filename sort pinned EVERY resume above EVERY
    deploy no matter how old. Four stale resumes then sat at the top of the
    history and pushed the day's real deploys toward (or past) the 20-item
    window, which reads as "today's runs are missing".

    Every meta has to be read to sort by time, so a half-written one is skipped
    rather than allowed to 500 the whole history view.
    """
    runs = []
    for p in RUNS_DIR.glob("*-meta.json"):
        try:
            runs.append(json.loads(p.read_text()))
        except (OSError, ValueError):
            log.warning("skipping unreadable run meta %s", p.name)
    runs.sort(key=lambda d: d.get("started_ts") or 0, reverse=True)
    return {"runs": runs[:_RUNS_SHOWN]}


# ---- Resume a halted deploy job -------------------------------------------
# Deploy state is durable in the job store (one row per app+version+platform),
# so a run that halted (session expired, App Privacy tracking gate, an ASC 4xx)
# is continued from where it stopped WITHOUT re-manufacturing — by job id, not by
# re-submitting the whole form. `resume --job` reruns the idempotent deploy
# phases against the stored plan.

def _child_env() -> dict:
    """Environment for a spawned pipeline child: pin PYTHONPATH to this package
    and forbid interactive session capture.

    No .env overlay any more. The child reads the file itself through
    load_config, which no longer inherits a frozen snapshot from anyone, so
    copying the file into the environment would only create a second path for the
    same values to arrive by — and, because a real environment variable outranks
    the file, a stale copy here would be the thing that wins. APPLE_SESSION_CAPTURE
    is set deliberately and does still outrank the file: a dashboard run is
    detached with stdin closed, so a child that tried to capture a session would
    open a Chrome window on the server or block on a prompt nobody can answer.
    """
    env = os.environ.copy()
    env["PYTHONPATH"] = PKG_ROOT + (os.pathsep + env["PYTHONPATH"]
                                    if env.get("PYTHONPATH") else "")
    env["APPLE_SESSION_CAPTURE"] = "0"
    return env


@app.get("/api/jobs")
async def api_jobs():
    """Every deploy job in the store, most-recent first, with when it last ran and
    whether it can be resumed (anything not already DONE)."""
    try:
        cfg = load_config(ENV_PATH)
    except Exception as e:
        return JSONResponse({"ok": False, "message": f"config not usable: {e}"},
                            status_code=502)
    jobs = []
    for j in JobStore(cfg.job_db_path).list():
        jobs.append({
            "id": j.id, "phase": j.phase.value, "status": j.status.value,
            "attempt_count": j.attempt_count, "last_error": j.last_error,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(j.updated_at)),
            "updated_ts": j.updated_at,
            "resumable": j.status.value != "DONE",
        })
    return {"ok": True, "jobs": jobs}


class ResumeBody(BaseModel):
    # Optional corrected input.json. When present, resume patches these fields onto
    # the stored plan (same app+version) and re-runs every phase — no re-manufacture.
    input: dict | None = None


@app.post("/api/jobs/{job_id}/resume")
async def api_resume_job(job_id: str, body: ResumeBody = ResumeBody()):
    """Continue one halted job by id. Verifies the job exists and is resumable,
    then launches `asc-pipeline resume --job <id>` as a tracked background run.
    With a corrected `input`, it is re-validated here and passed as `--input` so
    the fix (a taken product id, a missing screenshot/field) lands and the deploy
    completes — without re-generating the listing copy."""
    try:
        cfg = load_config(ENV_PATH)
        cfg.validate_runtime()
    except Exception as e:
        return JSONResponse({"ok": False, "stage": "asc-config",
            "message": f"ASC credentials not usable: {e}"}, status_code=502)
    job = JobStore(cfg.job_db_path).get(job_id)
    if job is None:
        return JSONResponse({"ok": False, "message":
            f"job {job_id} not found in the job store"}, status_code=404)
    if job.status.value == "DONE":
        return {"ok": True, "started": False,
                "message": f"job {job_id} is already DONE — nothing to resume."}

    # A corrected input is validated with the SAME gate a deploy uses before it can
    # reach the pipeline, so the browser can never queue a resume the CLI rejects.
    input_path = None
    if body.input is not None:
        errors = field_errors(body.input)
        if errors:
            return JSONResponse({"ok": False, "stage": "validation", "errors": errors},
                                status_code=422)

    # Refuse a second concurrent run on this job — another resume OR a deploy of
    # the same app+version (both write this same sqlite row). The job's app+version
    # come from its stored plan; match across deploy and resume run shapes.
    plan = job.payload.get("plan") or {}
    conflict = _active_run_for_target(
        job_id=job_id, bundle_id=job.payload.get("bundle_id"),
        version=(plan.get("version") or {}).get("versionString"))
    if conflict is not None:
        return JSONResponse({"ok": False, "message":
            f"a run for job {job_id} is already active (run {conflict['run_id']}). "
            f"Wait for it to finish or stop it first."}, status_code=409)

    run_id = "resume-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    log_path = RUNS_DIR / f"{run_id}.log"
    cmd = [sys.executable, "-m", "asc_pipeline", "resume", "--job", job_id]
    if body.input is not None:
        input_path = RUNS_DIR / f"{run_id}-input.json"
        input_path.write_text(json.dumps(body.input, indent=2, ensure_ascii=False) + "\n")
        cmd += ["--input", str(input_path)]
    log_f = open(log_path, "w")
    proc = subprocess.Popen(cmd, cwd=str(APP_HOME), env=_child_env(), stdout=log_f,
                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    meta = {"run_id": run_id, "pid": proc.pid, "mode": "resume", "job_id": job_id,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "started_ts": time.time(), "cmd": " ".join(cmd), "log": str(log_path),
            "input": str(input_path) if input_path else None}
    (RUNS_DIR / f"{run_id}-meta.json").write_text(json.dumps(meta, indent=2))
    RUNS[run_id] = {**meta, "proc": proc}
    msg = (f"Resuming job {job_id} with corrected input." if input_path
           else f"Resuming job {job_id}.")
    return {"ok": True, "started": True, "run_id": run_id, "pid": proc.pid,
            "job_id": job_id, "cmd": " ".join(cmd), "log": str(log_path), "message": msg}


def _pid_alive(pid) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False
