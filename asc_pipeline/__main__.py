"""CLI entrypoint.

    asc-pipeline                 start the dashboard
    asc-pipeline setup           interactive first-time config
    asc-pipeline run  --input f  validate -> manufacture -> deploy
    asc-pipeline agent1          run Agent-1 (the listing) alone on a typed concept (no deploy)
    asc-pipeline resume --job id continue a halted deploy from stored state
    asc-pipeline submit --job id create review submission
    asc-pipeline update          pull latest from GitHub
    asc-pipeline --version       print version
"""

from __future__ import annotations

import sys

if sys.version_info < (3, 11):
    sys.exit(f"asc-pipeline requires Python 3.11+, found {sys.version}")

_REQUIRED_PACKAGES = [
    ("pydantic", "pydantic"),
    ("httpx", "httpx"),
    ("jwt", "PyJWT"),
    ("cryptography", "cryptography"),
    ("langgraph", "langgraph"),
    ("websockets", "websockets"),
    ("yaml", "PyYAML"),
    ("dotenv", "python-dotenv"),
    ("fastapi", "fastapi"),
    ("uvicorn", "uvicorn"),
    ("jinja2", "Jinja2"),
]


def _check_deps() -> None:
    missing = []
    for mod, pkg in _REQUIRED_PACKAGES:
        try:
            __import__(mod)
        except ImportError:
            missing.append(pkg)
    if missing:
        sys.exit(
            f"missing dependencies: {', '.join(missing)}\n"
            f"install with: pip install {' '.join(missing)}"
        )


_check_deps()

import argparse
import asyncio
import json
import logging
import os
import re
import subprocess
from pathlib import Path

from . import __version__
from .config import Config, load_config
from .execution.auth.session import SessionAuth
from .execution.handlers import build_handlers
from .execution.jobs import JobStore
from .console_importer import load_input
from .generation.content_generator import make_agent1_content, ranked_json
from .generation.llm.nvidia_client import NvidiaError
from .halt import ConsoleImportError, InputBlocked, install_sigint_hard_exit
from .orchestrator import (
    PipelineHalt,
    build_asc_client,
    build_nvidia_client,
    close_llm,
    deploy_stage,
    ensure_app_stage,
    resolve_iris_for_run,
    resume_deploy,
    job_succeeded,
    manufacture_stage,
    session_state_path,
    shape_stage,
    submit_stage,
)

log = logging.getLogger("asc_pipeline")

EXIT_OK, EXIT_INPUT, EXIT_MANUFACTURE, EXIT_DEPLOY, EXIT_ERROR = 0, 2, 3, 4, 5

from .config import APP_HOME, OUTPUT_DIR, redact_key_like  # defined once in config.py


def _ensure_home() -> Path:
    for d in (APP_HOME, APP_HOME / "secrets", OUTPUT_DIR, APP_HOME / "runs"):
        d.mkdir(parents=True, exist_ok=True)
    return APP_HOME


# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------

_SETUP_FIELDS = [
    ("ASC_KEY_ID", "ASC Key ID (from AuthKey_<KEYID>.p8 filename)"),
    ("ASC_ISSUER_ID", "ASC Issuer ID (Users and Access > Integrations)"),
    ("ASC_P8_PATH", "full path to your AuthKey .p8 file"),
    ("NVIDIA_API_KEY", "NVIDIA API key (every agent runs on it)"),
    ("NVIDIA_MODEL", "NVIDIA model id (e.g. stepfun-ai/step-3.7-flash)"),
]


def _setup() -> int:
    home = _ensure_home()
    env_path = home / ".env"
    if env_path.exists():
        resp = input(f"config exists at {env_path}. overwrite? [y/N] ").strip().lower()
        if resp != "y":
            print("aborted")
            return EXIT_OK

    print(f"\nasc-pipeline setup  (config dir: {home})\n" + "-" * 50)

    values = {}
    for key, prompt in _SETUP_FIELDS:
        while True:
            val = input(f"  {prompt}: ").strip()
            if val:
                values[key] = val
                break
            print(f"    required")

    bundled = Path(__file__).resolve().parent / ".env.example"
    if bundled.is_file():
        content = bundled.read_text()
        for key, val in values.items():
            content = re.sub(rf"^{key}=.*$", f"{key}={val}", content, flags=re.MULTILINE)
        content = re.sub(
            r"^JOB_DB_PATH=.*$",
            f"JOB_DB_PATH={home / 'asc_jobs.db'}",
            content, flags=re.MULTILINE,
        )
    else:
        content = "\n".join(f"{k}={v}" for k, v in values.items()) + "\n"
        content += f"JOB_DB_PATH={home / 'asc_jobs.db'}\n"

    env_path.write_text(content)
    print(f"\nwrote {env_path}")
    print(f"config dir: {home}")
    print("\nstart the dashboard:")
    print("    asc-pipeline")
    return EXIT_OK


# ---------------------------------------------------------------------------
# dashboard (default command)
# ---------------------------------------------------------------------------

def _dashboard(port: int) -> int:
    env_path = APP_HOME / ".env"
    if not env_path.exists():
        print("not configured yet — run 'asc-pipeline setup' first")
        return EXIT_ERROR
    _ensure_home()
    os.chdir(APP_HOME)
    import uvicorn
    print(f"dashboard: http://localhost:{port}")
    print(f"config:    {APP_HOME}")
    uvicorn.run("asc_pipeline.dashboard.server:app", host="0.0.0.0", port=port, access_log=False)
    return EXIT_OK


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------

_REPO = "git+https://github.com/krish-dabhi-beetonz/Apps-store-connect-deployment-flow.git"


def _update() -> int:
    print(f"current: {__version__}")
    result = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--upgrade", _REPO],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"update failed:\n{result.stderr.strip()}")
        return EXIT_ERROR
    from importlib.metadata import version as pkg_version
    new = pkg_version("asc-pipeline")
    if new == __version__:
        print(f"already on latest ({__version__})")
    else:
        print(f"updated: {__version__} -> {new}")
    return EXIT_OK


# ---------------------------------------------------------------------------
# run / submit / validate / import (unchanged logic)
# ---------------------------------------------------------------------------

def _store_submission(submission: dict, pi: PipelineInput) -> Path:
    """Write the manufactured submission to the repo's output/ folder
    (output/<bundle>-<version>.json). Also emits the "submission stored:" stage
    marker the dashboard's run tracker watches for.

    Anchored to config.OUTPUT_DIR (the repo's visible output/), NOT to cwd or
    APP_HOME. A bare Path("output") wrote next to wherever the process launched;
    APP_HOME put it in the hidden ~/.asc-pipeline/output the operator could not
    see. OUTPUT_DIR is the one definition the dashboard read-back imports too, so
    writer and reader agree regardless of cwd."""
    out = OUTPUT_DIR / f"{pi.app.bundle_id}-{pi.app.version_string}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(submission, indent=2, ensure_ascii=False) + "\n")
    log.info("submission stored: %s", out)
    _store_agent1_metadata(submission, pi)
    return out


def _store_agent1_metadata(submission: dict, pi: PipelineInput) -> Path | None:
    """Write Agent-1's three fields on their own, as JSON
    (output/<bundle>-<version>.agent1.json).

    They are in the submission too, mixed in with everything Agent-2 and Agent-3
    produced. On their own they are the answer to "what did the keyword research
    decide", which is the question asked after every run — and the name in this
    file is the name pushed to the app record.

    Returns None rather than raising when there is no listing: this is an extra
    artifact beside the submission, and it must never be the reason a
    manufactured run fails after the submission itself was stored."""
    listings = submission.get("listings") or []
    if not listings:
        log.warning("no listing in the submission — agent-1 metadata not written")
        return None
    listing = listings[0]
    out = OUTPUT_DIR / f"{pi.app.bundle_id}-{pi.app.version_string}.agent1.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(ranked_json(listing) + "\n")
    log.info("agent-1 metadata stored: %s  name=%r subtitle=%r keywords=%d bytes",
             out, listing["name"], listing.get("subtitle", ""),
             len(listing.get("keywords", "").encode("utf-8")))
    return out


def _print_submit_success(submission_id: str, state: str | None) -> None:
    bar = "=" * 66
    print(f"\n{bar}\n[OK] Deployment completed successfully.\n"
          f"     Status:   submitted to App Review — now UNDER REVIEW"
          + (f"  [{state}]" if state else "") + "\n"
          f"     Review submission id: {submission_id}\n"
          "     Apple's review typically takes a few days to ~2-3 weeks; you'll get\n"
          "     an email when it's approved, and it then goes live per your release setting.\n"
          f"{bar}\n")


async def _submit_after_deploy(cfg: Config, job, wait: bool) -> int:
    """Full mode: create the review submission on the job deploy just produced,
    instead of stopping at the manual gate."""
    asc = build_asc_client(cfg)
    try:
        submission_id, state = await submit_stage(
            asc, job, wait=wait,
            interval=cfg.poll_interval_seconds, timeout=cfg.poll_timeout_seconds)
    except PipelineHalt as e:
        # One line per blocker, like every other halt in this file. `log.error("%s", e)`
        # printed all of them as one run-on line.
        if len(e.reasons) > 1:
            log.error("SUBMIT BLOCKED — %d blockers, fix them in this order:", len(e.reasons))
        for i, r in enumerate(e.reasons, 1):
            log.error("  %d. %s", i, r) if len(e.reasons) > 1 else log.error("SUBMIT BLOCKED: %s", r)
        return EXIT_DEPLOY
    finally:
        await asc.aclose()
    log.info("review submission created: %s", submission_id)
    _print_submit_success(submission_id, state)
    return EXIT_OK


def _ask(label: str, default: str = "") -> str:
    answer = input(f"{label}{f' [{default}]' if default else ''}: ").strip()
    return answer or default


async def _agent1(cfg: Config) -> int:
    """Run Agent-1 alone on a concept typed at the terminal. No input.json, no
    front gate, no other agent, no App Store Connect — the six answers below are
    every field build_content_user() puts in front of the model.
    """
    print("Agent-1 (listing) — answer six questions, blank keeps the default.\n")
    concept = {
        "app_name": _ask("Brand / reserved name"),
        "pitch": _ask("One-line pitch"),
        "features": [f.strip() for f in _ask("Features (comma separated)").split(",") if f.strip()],
        "audience": _ask("Audience"),
        "tone": _ask("Tone", "plain"),
        "primaryCategory": _ask("Primary category", "UTILITIES"),
        "versionString": _ask("Version", "1.0.0"),
        "changelog": [],
    }
    if not concept["pitch"]:
        log.error("a pitch is required — Agent-1 has nothing to write from")
        return EXIT_INPUT

    # The one agent that writes the listing, run alone on a typed concept.
    llm = build_nvidia_client(cfg)
    node = make_agent1_content(llm, cfg.llm_max_attempts, cfg.llm_temperature_content)
    try:
        out = await node({"concept": concept})
    except NvidiaError as e:
        log.error("AGENT-1 HALT: LLM call failed: %s", e)
        return EXIT_MANUFACTURE
    finally:
        await close_llm(llm)

    if not out.get("content"):
        for f in out.get("findings", []):
            log.error("AGENT-1 HALT: %s: %s", f.field, f.message)
        return EXIT_MANUFACTURE
    content = out["content"]
    print(json.dumps(content, indent=2, ensure_ascii=False))
    # The validator halts on a HARD limit, but the prompt also states targets
    # nothing enforces (promotionalText 130-145 of the checked 100-170) and those
    # are invisible in the JSON.
    print("\n--- field spend (target from the prompt) ---")
    for field, target in (("name", "24-30"), ("subtitle", "26-30"),
                          ("promotionalText", "130-145"), ("description", "700-4000"),
                          ("whatsNew", "-"), ("reviewNotes", "-")):
        print(f"{field:>16}  {len(content.get(field) or ''):>5} chars   {target}")
    return EXIT_OK


async def _run(cfg: Config, input_path: str, dry_run: bool,
               submit: bool = False, wait: bool = False) -> int:
    try:
        pi, _coverage = load_input(input_path)
    except InputBlocked as e:
        for f in e.findings:
            log.error("INPUT BLOCKED %s: %s", f.field, f.message)
        return EXIT_INPUT
    except ConsoleImportError as e:
        for p in e.problems:
            log.error("CONSOLE IMPORT BLOCKED: %s", p)
        return EXIT_INPUT
    log.info("input valid: %s v%s (%d features)",
             pi.app.bundle_id, pi.app.version_string, len(pi.concept.features))

    llm = build_nvidia_client(cfg)

    if dry_run:
        try:
            submission = await manufacture_stage(
                llm, pi, cfg.llm_max_attempts,
                content_temperature=cfg.llm_temperature_content,
                privacy_temperature=cfg.llm_temperature_privacy,
)
        except PipelineHalt as e:
            for r in e.reasons:
                log.error("MANUFACTURE HALT: %s", r)
            return EXIT_MANUFACTURE
        finally:
            await close_llm(llm)
        log.info("manufacture ok: %d listing(s)", len(submission.get("listings", [])))
        _store_submission(submission, pi)
        plan = shape_stage(submission, pi)
        print(json.dumps({"submission": submission, "plan": plan}, indent=2))
        log.info("dry-run: manufacture + shape complete, no deploy")
        return EXIT_OK

    cfg.validate_runtime()
    store = JobStore(cfg.job_db_path)
    asc = build_asc_client(cfg)
    # session_state_path(cfg), NOT the raw cfg.apple_session_state_path: the latter
    # is None unless APPLE_SESSION_STATE_PATH is set, which pointed the PUSH_SESSION
    # phase at a null path — so cookie_header() raised and recover(None) short-
    # circuited without ever reading Chrome, halting even when a session had been
    # captured or pasted. The dashboard paste, resolve_iris_for_run, and Chrome
    # recovery all write to session_state_path(cfg); the deploy phase must read it.
    session = SessionAuth(cfg.apple_id, session_state_path(cfg))
    iris = await resolve_iris_for_run(cfg, asc, pi)
    # Agent-1 hands the app name straight to app creation, so a record created by
    # this run carries that name rather than the working title in input.app.name.
    # Only a CREATE waits on it; an existing app is found by one GET and the two
    # stages overlap exactly as before.
    name_ready: asyncio.Future = asyncio.get_running_loop().create_future()
    mf_task = asyncio.create_task(
        manufacture_stage(llm, pi, cfg.llm_max_attempts,
                          content_temperature=cfg.llm_temperature_content,
                          privacy_temperature=cfg.llm_temperature_privacy,
                          name_ready=name_ready))
    ea_task = asyncio.create_task(ensure_app_stage(asc, iris, pi, name_ready))
    try:
        submission, app_id = await asyncio.gather(mf_task, ea_task)
    except PipelineHalt as e:
        for r in e.reasons:
            log.error("%s HALT: %s", e.stage.upper(), r)
        await asc.aclose()
        return EXIT_MANUFACTURE if e.stage == "manufacture" else EXIT_DEPLOY
    finally:
        for t in (mf_task, ea_task):
            t.cancel()
        await asyncio.gather(mf_task, ea_task, return_exceptions=True)
        await close_llm(llm)
        if iris is not None:
            await iris.aclose()

    log.info("App Store Connect: app %s ready (app_id=%s)", pi.app.bundle_id, app_id)
    log.info("manufacture ok: %d listing(s)", len(submission.get("listings", [])))
    _store_submission(submission, pi)

    plan = shape_stage(submission, pi)
    try:
        job = await deploy_stage(plan, pi.app.bundle_id, store,
                                 build_handlers(asc, session), cfg.deploy_max_attempts_per_phase,
                                 app_id=app_id)
    finally:
        await asc.aclose()

    if not job_succeeded(job):
        log.error("DEPLOY %s at phase %s: %s", job.status, job.phase, job.last_error)
        log.error("resume with the same command once the cause is fixed (job %s)", job.id)
        return EXIT_DEPLOY

    log.info("deploy ok: job=%s version=%s", job.id, job.payload.get("version_id"))
    if submit:
        return await _submit_after_deploy(cfg, job, wait)
    if plan["manual_submit"]:
        print(f"\nMetadata pushed and verified. MANUAL SUBMIT GATE.\n"
              f"Review in App Store Connect, then run:\n"
              f"    asc-pipeline submit --job {job.id} --wait\n")
    return EXIT_OK


def _load_submission(bundle_id: str, version: str) -> dict | None:
    """The manufactured content (listings) a prior run stored, read back so
    resume --input can re-shape the plan with corrected input WITHOUT re-running
    the LLM. Same path _store_submission writes."""
    p = OUTPUT_DIR / f"{bundle_id}-{version}.json"
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def _reshape_for_resume(input_path: str, bundle_id: str, stored_plan: dict) -> dict | None:
    """Build a fresh plan from corrected input + the ALREADY-manufactured content,
    for `resume --input`. The generated copy (name/subtitle/keywords/description)
    is reused as-is; only the deterministic fields the operator can fix — product
    ids, prices, screenshots, review contact, URLs, availability, release — are
    taken from the new input. No LLM call. Returns None (and logs why) if the
    input is blocked, targets a different app/version, or the stored content is
    gone."""
    try:
        pi, _coverage = load_input(input_path)
    except InputBlocked as e:
        for f in e.findings:
            log.error("INPUT BLOCKED %s: %s", f.field, f.message)
        return None
    except ConsoleImportError as e:
        for p in e.problems:
            log.error("CONSOLE IMPORT BLOCKED: %s", p)
        return None
    # bundle + version + platform are exactly the job id (deploy:bundle:ver:plat),
    # so all three must match or the reshaped plan would target a different job.
    version = (stored_plan.get("version") or {}).get("versionString")
    platform = stored_plan.get("platform")
    if (pi.app.bundle_id != bundle_id or pi.app.version_string != version
            or pi.app.platform != platform):
        log.error("resume --input must be the SAME app, version and platform as "
                  "the job (%s v%s %s); the input is %s v%s %s. A different target "
                  "is a fresh deploy, not a resume.", bundle_id, version, platform,
                  pi.app.bundle_id, pi.app.version_string, pi.app.platform)
        return None
    submission = _load_submission(bundle_id, version)
    if submission is None:
        log.error("no stored manufactured content at output/%s-%s.json — resume "
                  "--input patches new input onto the existing generated copy, but "
                  "that copy is gone. Run a full deploy from the form to regenerate.",
                  bundle_id, version)
        return None
    log.info("resume --input: re-shaped plan from corrected input + stored content "
             "(no re-manufacture)")
    return shape_stage(submission, pi)


async def _resume(cfg: Config, job_id: str, submit: bool, wait: bool,
                  input_path: str | None = None) -> int:
    """Continue a halted/failed deploy job.

    Without --input: resume FROM the phase it stopped at, using the stored plan
    unchanged (no re-manufacture, earlier phases not repeated).

    With --input: re-shape the plan from the corrected input plus the already-
    manufactured content, then rewind and re-run every phase so the fix lands
    wherever it belongs — this is how a missing/wrong field (a taken product id, a
    missing screenshot, an empty contact) is filled in and the deploy completed,
    without re-running the LLM or starting a brand-new deployment."""
    cfg.validate_runtime()
    store = JobStore(cfg.job_db_path)
    job = store.get(job_id)
    if job is None:
        log.error("no job %s", job_id)
        return EXIT_ERROR
    stored_plan = job.payload.get("plan")
    bundle_id = job.payload.get("bundle_id")
    if not stored_plan or not bundle_id:
        log.error("job %s has no stored plan to resume (payload missing plan/bundle_id)", job_id)
        return EXIT_ERROR

    reshaped_plan = None
    if input_path:
        reshaped_plan = _reshape_for_resume(input_path, bundle_id, stored_plan)
        if reshaped_plan is None:
            return EXIT_INPUT

    asc = build_asc_client(cfg)
    session = SessionAuth(cfg.apple_id, session_state_path(cfg))
    handlers = build_handlers(asc, session)
    try:
        if reshaped_plan is not None:
            # deploy_stage + _prime_resume: overlay the new plan and rewind, so the
            # corrected fields re-apply through every idempotent phase.
            job = await deploy_stage(reshaped_plan, bundle_id, store, handlers,
                                     cfg.deploy_max_attempts_per_phase,
                                     job_id=job_id, app_id=job.payload.get("app_id"))
        else:
            job = await resume_deploy(job_id, store, handlers,
                                      cfg.deploy_max_attempts_per_phase)
    finally:
        await asc.aclose()

    if not job_succeeded(job):
        log.error("DEPLOY %s at phase %s: %s", job.status, job.phase, job.last_error)
        log.error("resume with the same command once the cause is fixed (job %s)", job.id)
        return EXIT_DEPLOY

    log.info("deploy ok: job=%s version=%s", job.id, job.payload.get("version_id"))
    if submit:
        return await _submit_after_deploy(cfg, job, wait)
    if job.payload.get("plan", {}).get("manual_submit"):
        print(f"\nMetadata pushed and verified. MANUAL SUBMIT GATE.\n"
              f"Review in App Store Connect, then run:\n"
              f"    asc-pipeline submit --job {job.id} --wait\n")
    return EXIT_OK


async def _submit(cfg: Config, job_id: str, wait: bool) -> int:
    cfg.validate_runtime()
    store = JobStore(cfg.job_db_path)
    job = store.get(job_id)
    if job is None:
        log.error("no job %s", job_id)
        return EXIT_ERROR
    asc = build_asc_client(cfg)
    try:
        submission_id, state = await submit_stage(
            asc, job, wait=wait,
            interval=cfg.poll_interval_seconds, timeout=cfg.poll_timeout_seconds)
    except PipelineHalt as e:
        # One line per blocker, like every other halt in this file. `log.error("%s", e)`
        # printed all of them as one run-on line.
        if len(e.reasons) > 1:
            log.error("SUBMIT BLOCKED — %d blockers, fix them in this order:", len(e.reasons))
        for i, r in enumerate(e.reasons, 1):
            log.error("  %d. %s", i, r) if len(e.reasons) > 1 else log.error("SUBMIT BLOCKED: %s", r)
        return EXIT_DEPLOY
    finally:
        await asc.aclose()
    log.info("review submission created: %s", submission_id)
    _print_submit_success(submission_id, state)
    return EXIT_OK


def _validate_input(input_path: str) -> int:
    try:
        pi, _coverage = load_input(input_path)
    except InputBlocked as e:
        for f in e.findings:
            print(f"BLOCKED {f.field}: {f.message}")
        return EXIT_INPUT
    except ConsoleImportError as e:
        for p in e.problems:
            print(f"BLOCKED {p}")
        return EXIT_INPUT
    print(f"OK: input valid for {pi.app.bundle_id} v{pi.app.version_string} ({len(pi.concept.features)} features)")
    return EXIT_OK


def _import_console(input_path: str, out_path: str) -> int:
    from .console_importer import import_console_document
    from .halt import ConsoleImportError
    with open(input_path) as fh:
        doc = json.load(fh)
    try:
        pi, report = import_console_document(doc)
    except ConsoleImportError as e:
        for p in e.problems:
            print(f"BLOCKED {p}")
        return EXIT_INPUT
    except InputBlocked as e:
        for f in e.findings:
            print(f"BLOCKED {f.field}: {f.message}")
        return EXIT_INPUT
    with open(out_path, "w") as fh:
        json.dump(pi.model_dump(), fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    for status in ("mapped", "defaulted", "ignored", "unsupported"):
        rows = [c for c in report if c.status == status]
        if rows:
            print(f"\n{status.upper()} ({len(rows)})")
            for c in rows:
                print(f"  {c.section}.{c.field}: {c.detail}")
    print(f"\nwrote {out_path} — verify with: asc-pipeline validate-input --input {out_path}")
    return EXIT_OK


# ---------------------------------------------------------------------------
# config loader with friendly error
# ---------------------------------------------------------------------------

def _log_config_source(cfg: Config) -> None:
    """Name the .env actually loaded and what came out of it, before any work.

    Nothing logged this, and several failures hid behind the silence: a .env
    switched to another provider that was never read (the edited file was the
    repo's, not APP_HOME's), and a key that could not authenticate against the
    configured endpoint, which surfaced only as a 401 minutes into a deploy.
    The warnings themselves live on Config so the dashboard reports the same
    ones from the same code.
    """
    log.info("config: %s", APP_HOME / ".env")
    # redact_key_like, not the raw value: an endpoint that holds a mistyped API
    # key would otherwise print the key in full on every run — which is exactly
    # what happened, into a log the operator then pasted elsewhere.
    log.info("  agents: %s | model %s | key %s",
             redact_key_like(cfg.nvidia_base_url), cfg.nvidia_model or "(unset)",
             cfg.nvidia_key_fingerprint())
    for w in cfg.config_warnings():
        log.warning("CONFIG: %s", w)


def _load_config_or_exit():
    try:
        return load_config(APP_HOME / ".env")
    except RuntimeError as e:
        logging.basicConfig(level="INFO", format="%(levelname)s %(name)s: %(message)s")
        log.error("CONFIG: %s", e)
        log.error("Run 'asc-pipeline setup' to configure.")
        return None


# ---------------------------------------------------------------------------
# main — no subcommand = dashboard
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="asc-pipeline",
        description="App Store Connect deployment pipeline.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--port", type=int, default=8787, help="dashboard port (default: 8787)")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("setup", help="interactive first-time configuration")
    sub.add_parser("update", help="update to the latest version")

    p_run = sub.add_parser("run", help="validate -> manufacture -> deploy")
    p_run.add_argument("--input", required=True)
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--submit", action="store_true",
                       help="after a successful deploy, create the App Review submission (full deploy)")
    p_run.add_argument("--wait", action="store_true",
                       help="with --submit, wait for a PROCESSING build to finish before submitting")

    p_res = sub.add_parser("resume", help="continue a halted deploy job from its stored state")
    p_res.add_argument("--job", required=True)
    p_res.add_argument("--input",
                       help="corrected input.json to patch onto the stored plan "
                            "(same app+version) — fixes missing/wrong fields and "
                            "re-runs every phase, without re-manufacturing")
    p_res.add_argument("--submit", action="store_true",
                       help="on success, also create the review submission")
    p_res.add_argument("--wait", action="store_true",
                       help="with --submit, wait for a PROCESSING build to finish before submitting")

    p_sub = sub.add_parser("submit", help="create the review submission for a deployed job")
    p_sub.add_argument("--job", required=True)
    p_sub.add_argument("--wait", action="store_true")

    sub.add_parser("agent1", help="run Agent-1 (the whole listing) alone on a concept typed at the prompt")

    p_val = sub.add_parser("validate-input", help="check an input.json")
    p_val.add_argument("--input", required=True)

    p_imp = sub.add_parser("import-console", help="convert console document to pipeline input")
    p_imp.add_argument("--input", required=True)
    p_imp.add_argument("--out", required=True)

    install_sigint_hard_exit()
    args = parser.parse_args(argv)

    # no subcommand = start dashboard
    if args.cmd is None:
        return _dashboard(args.port)
    if args.cmd == "setup":
        return _setup()
    if args.cmd == "update":
        return _update()

    cfg = None
    if args.cmd in ("run", "submit", "resume", "agent1"):
        cfg = _load_config_or_exit()
        if cfg is None:
            return EXIT_ERROR
    logging.basicConfig(level=getattr(cfg, "log_level", "INFO") if cfg else "INFO",
                        format="%(levelname)s %(name)s: %(message)s")
    if cfg is not None:
        _log_config_source(cfg)

    if args.cmd == "run":
        return asyncio.run(_run(cfg, args.input, args.dry_run,
                                submit=args.submit, wait=args.wait))
    if args.cmd == "resume":
        return asyncio.run(_resume(cfg, args.job, submit=args.submit, wait=args.wait,
                                   input_path=args.input))
    if args.cmd == "submit":
        return asyncio.run(_submit(cfg, args.job, args.wait))
    if args.cmd == "agent1":
        return asyncio.run(_agent1(cfg))
    if args.cmd == "validate-input":
        return _validate_input(args.input)
    if args.cmd == "import-console":
        return _import_console(args.input, args.out)
    return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
