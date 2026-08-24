"""CLI entrypoint.

    python -m asc_pipeline run    --input input.json [--dry-run]
    python -m asc_pipeline submit --job <job-id> [--wait]
    python -m asc_pipeline validate-input --input input.json

`run` executes: input validation -> manufacture -> shape -> deploy phases, then
STOPS at the hard manual submit gate (it does not auto-submit). `submit` creates
the review submission for an already-deployed job and then STOPS with a success
banner — the app is UNDER REVIEW. Apple's review takes days-to-weeks and is not
waited on. `--wait` only waits for the uploaded build to finish processing before
submitting (not for the review itself).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import subprocess
import sys

from . import __version__
from .config import Config, load_config
from .execution.auth.session import SessionAuth
from .execution.handlers import build_handlers
from .execution.jobs import JobStore
from .console_importer import load_input
from .halt import ConsoleImportError, InputBlocked, install_sigint_hard_exit
from .orchestrator import (
    PipelineHalt,
    build_asc_client,
    build_manufacture_clients,
    close_llm,
    deploy_stage,
    ensure_app_stage,
    resolve_iris_for_run,
    job_succeeded,
    build_aso_engine,
    manufacture_stage,
    shape_stage,
    submit_stage,
)

log = logging.getLogger("asc_pipeline")

EXIT_OK, EXIT_INPUT, EXIT_MANUFACTURE, EXIT_DEPLOY, EXIT_ERROR = 0, 2, 3, 4, 5


async def _run(cfg: Config, input_path: str, dry_run: bool) -> int:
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

    llm, aso_llm = build_manufacture_clients(cfg)
    # Agent-4's engine (None when ASO_ENABLED=0). Built once per run: it holds no
    # sockets between calls, so there is nothing to close on a halt path.
    aso = build_aso_engine(cfg)

    # Dry run touches no Apple endpoint: manufacture + shape only.
    if dry_run:
        try:
            submission = await manufacture_stage(llm, pi, cfg.llm_max_attempts,
                                                 privacy_temperature=cfg.llm_temperature_privacy,
                                                 aso=aso, aso_temperature=cfg.llm_temperature_aso,
                                                 aso_client=aso_llm)
        except PipelineHalt as e:
            for r in e.reasons:
                log.error("MANUFACTURE HALT: %s", r)
            return EXIT_MANUFACTURE
        finally:
            await close_llm(llm, aso_llm)
        plan = shape_stage(submission, pi)
        print(json.dumps({"submission": submission, "plan": plan}, indent=2))
        log.info("dry-run: manufacture + shape complete, no deploy")
        return EXIT_OK

    cfg.validate_runtime()
    store = JobStore(cfg.job_db_path)
    asc = build_asc_client(cfg)
    session = SessionAuth(cfg.apple_id, cfg.apple_session_state_path)  # for the deploy privacy phase
    # In-flow session step: only asks for a session when the app must be created;
    # an existing app is reused with none. Set APPLE_SESSION_STATE_PATH to skip it.
    iris = await resolve_iris_for_run(cfg, asc, pi)
    # Manufacture (LLM-bound) and app provisioning (REST/Iris-bound) share no data
    # and run concurrently, so provisioning hides under LLM latency — for an app
    # that already exists it is a single overlapped GET, adding no wall-clock.
    mf_task = asyncio.create_task(
        manufacture_stage(llm, pi, cfg.llm_max_attempts,
                          privacy_temperature=cfg.llm_temperature_privacy,
                          aso=aso, aso_temperature=cfg.llm_temperature_aso,
                          aso_client=aso_llm))
    ea_task = asyncio.create_task(ensure_app_stage(asc, iris, pi))
    try:
        submission, app_id = await asyncio.gather(mf_task, ea_task)
    except PipelineHalt as e:
        for r in e.reasons:
            log.error("%s HALT: %s", e.stage.upper(), r)
        await asc.aclose()
        return EXIT_MANUFACTURE if e.stage == "manufacture" else EXIT_DEPLOY
    finally:
        # If one stage failed, the other may still be mid-flight. Cancel and await
        # it BEFORE closing the clients, otherwise aclose() yanks the socket out
        # from under a running request — which surfaced as spurious "transport
        # error" retries against an already-closed client.
        for t in (mf_task, ea_task):
            t.cancel()
        await asyncio.gather(mf_task, ea_task, return_exceptions=True)
        await close_llm(llm, aso_llm)
        if iris is not None:
            await iris.aclose()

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

    log.info("DEPLOY complete. job=%s version=%s", job.id, job.payload.get("version_id"))
    if plan["manual_submit"]:
        print(f"\nMetadata pushed and verified. MANUAL SUBMIT GATE.\n"
              f"Review in App Store Connect, then run:\n"
              f"    python -m asc_pipeline submit --job {job.id} --wait\n")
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
        log.error("%s", e)
        return EXIT_DEPLOY
    finally:
        await asc.aclose()
    log.info("review submission created: %s", submission_id)
    bar = "=" * 66
    print(f"\n{bar}\n[OK] Deployment completed successfully.\n"
          f"     Status:   submitted to App Review — now UNDER REVIEW"
          + (f"  [{state}]" if state else "") + "\n"
          f"     Review submission id: {submission_id}\n"
          "     Apple's review typically takes a few days to ~2-3 weeks; you'll get\n"
          "     an email when it's approved, and it then goes live per your release setting.\n"
          f"{bar}\n")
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
    print(f"\nwrote {out_path} — verify with: python -m asc_pipeline validate-input --input {out_path}")
    return EXIT_OK


_REPO = "git+https://github.com/krishdabhibeetonz-dotcom/Apps-store-connect-deployment-flow.git"


def _update() -> int:
    print(f"current version: {__version__}")
    print("checking for updates...")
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


def _load_config_or_exit():
    """Config problems are the first thing a fresh clone hits, and a traceback is
    the wrong way to report one. load_config's RuntimeError already names the
    missing vars, the .env path it checked and whether dotenv is installed — that
    message IS the fix instructions, so print it and exit instead of burying it
    under a stack. Caught here at the call site, not around the whole run, so a
    genuine RuntimeError deeper in the pipeline keeps its traceback.
    """
    try:
        return load_config()
    except RuntimeError as e:
        logging.basicConfig(level="INFO", format="%(levelname)s %(name)s: %(message)s")
        log.error("CONFIG: %s", e)
        log.error("Copy .env.example to .env and fill it in, or export the variables.")
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="asc-pipeline")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="validate -> manufacture -> deploy (stops at manual submit gate)")
    p_run.add_argument("--input", required=True)
    p_run.add_argument("--dry-run", action="store_true", help="manufacture + shape only, no deploy")

    p_sub = sub.add_parser("submit", help="create the review submission for a deployed job")
    p_sub.add_argument("--job", required=True)
    p_sub.add_argument("--wait", action="store_true",
                       help="wait for the uploaded build to finish processing before submitting "
                            "(does NOT wait for Apple's review)")

    p_val = sub.add_parser("validate-input", help="check an input.json without running anything")
    p_val.add_argument("--input", required=True)

    p_imp = sub.add_parser("import-console",
                           help="convert an ASC console-shaped document to pipeline input.json")
    p_imp.add_argument("--input", required=True, help="console document (sections of field/value)")
    p_imp.add_argument("--out", required=True, help="where to write the pipeline input.json")

    sub.add_parser("update", help="update asc-pipeline to the latest version")

    install_sigint_hard_exit()
    args = parser.parse_args(argv)

    if args.cmd == "update":
        return _update()

    cfg = None
    if args.cmd in ("run", "submit"):
        cfg = _load_config_or_exit()
        if cfg is None:
            return EXIT_ERROR
    logging.basicConfig(level=getattr(cfg, "log_level", "INFO") if cfg else "INFO",
                        format="%(levelname)s %(name)s: %(message)s")

    if args.cmd == "run":
        return asyncio.run(_run(cfg, args.input, args.dry_run))
    if args.cmd == "submit":
        return asyncio.run(_submit(cfg, args.job, args.wait))
    if args.cmd == "validate-input":
        return _validate_input(args.input)
    if args.cmd == "import-console":
        return _import_console(args.input, args.out)
    return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
