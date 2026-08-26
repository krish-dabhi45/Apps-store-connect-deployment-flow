"""Deployment dashboard — a thin FastAPI layer over the existing pipeline.

Validation is never reimplemented here: /api/validate runs the input through the
SAME PipelineInput contract and validate_input() front gate the pipeline uses,
so the form can never accept something run_pipeline.py would reject.

/api/submit re-validates, asks App Store Connect where the app already is
(assess_progress, over the JWT API), then writes the input.json and launches
run_pipeline.py as a background process. /api/runs/{id} reports its status.

Run from the repo root:
    uvicorn dashboard.server:app --reload --port 8787
"""

from __future__ import annotations

import json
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

from ..config import load_config
from ..halt import InputBlocked
from ..input_validator import validate_input
from ..orchestrator import assess_progress, build_asc_client
from ..raw_input import PipelineInput

PKG_DIR = Path(__file__).resolve().parent
CWD = Path.cwd()
RUNS_DIR = CWD / "runs"
RUNS_DIR.mkdir(exist_ok=True)

app = FastAPI(title="ASC Deployment Dashboard")
app.mount("/static", StaticFiles(directory=PKG_DIR / "static"), name="static")
templates = Jinja2Templates(directory=PKG_DIR / "templates")

# In-memory registry of launched pipeline processes; metadata is also persisted
# next to each run's input/log files so a server restart still shows history.
RUNS: dict[str, dict] = {}

MODE_FLAGS = {
    "deploy": [],                 # full deploy, stop at the manual submit gate
    "dry-run": ["--dry-run"],     # manufacture + shape only, no Apple contact
    "full": ["--full"],           # deploy + auto-submit to App Review
}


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


EXAMPLES_DIR = CWD / "examples"


def _example_names() -> list[str]:
    """Bundled input.json examples, top level only.

    examples/console/ holds App Store Connect console exports, which are a
    different schema handled by console_importer.py — offering them here would
    hand the form a document the contract rejects by design.
    """
    if not EXAMPLES_DIR.is_dir():
        return []
    return sorted(p.name for p in EXAMPLES_DIR.glob("*.json"))


@app.get("/api/examples")
async def api_examples():
    """Names only. The form fetches one by name when the operator picks it."""
    return {"examples": _example_names()}


@app.get("/api/examples/{name}")
async def api_example(name: str):
    """One example, by exact name.

    Matched against the directory listing rather than joined onto a path: a name
    is served only if it is already one of the files we chose to publish, so
    "../.env" and friends are not rejected by a filter — they simply never match.
    """
    if name not in _example_names():
        return JSONResponse({"ok": False, "message": f"no such example {name!r}"},
                            status_code=404)
    try:
        return {"ok": True, "name": name,
                "input": json.loads((EXAMPLES_DIR / name).read_text())}
    except (OSError, ValueError) as e:
        return JSONResponse({"ok": False, "message": f"{name} is not readable JSON: {e}"},
                            status_code=500)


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

    # 2. Ask App Store Connect where this app/version already is (JWT API).
    #    Dry runs never contact Apple, so they skip the check too.
    asc_info = None
    if body.mode != "dry-run":
        try:
            cfg = load_config(CWD / ".env")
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
    log_f = open(log_path, "w")
    proc = subprocess.Popen(cmd, cwd=str(CWD), stdout=log_f, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL)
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
    if run is None:
        return JSONResponse({"ok": False, "message": "unknown or expired run"},
                            status_code=404)
    proc = run.get("proc")
    if proc is None or proc.poll() is not None:
        return {"ok": True, "message": "already finished", "stopped": False}
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
    return {"ok": True, "message": "deployment stopped", "stopped": True}


def manufactured_listing(meta: dict) -> dict | None:
    """The three App Store fields the run actually produced, read from the
    submission JSON run_pipeline.py writes to output/.

    Read, not recomputed — same rule as validation. These are the fields Agent-4a
    decides, and the operator has no other way to see what ASO chose short of
    opening the file or reading the log. Byte counts are included because keywords
    is capped in UTF-8 BYTES, not characters, and an accented term costs two.
    """
    bundle, version = meta.get("bundle_id"), meta.get("version")
    if not (bundle and version):
        return None
    path = CWD / "output" / f"{bundle}-{version}.json"
    try:
        listing = json.loads(path.read_text())["listings"][0]
    except (OSError, ValueError, KeyError, IndexError):
        return None                      # not manufactured yet, or a shape we do not own
    return {f: {"text": listing.get(f, ""),
                "chars": len(listing.get(f, "")),
                "bytes": len(listing.get(f, "").encode("utf-8"))}
            for f in ("name", "subtitle", "keywords")}


@app.get("/api/runs")
async def api_runs():
    metas = sorted(RUNS_DIR.glob("*-meta.json"), reverse=True)
    return {"runs": [json.loads(p.read_text()) for p in metas[:20]]}


def _pid_alive(pid) -> bool:
    if not pid:
        return False
    try:
        import os
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False
