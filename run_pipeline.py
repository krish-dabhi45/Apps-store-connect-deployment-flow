#!/usr/bin/env python3
"""Run the entire App Store Connect pipeline in one command.

    python run_pipeline.py --input input.json
    python run_pipeline.py --input input.json --dry-run
    python run_pipeline.py --input input.json --submit --wait
    python run_pipeline.py --input input.json --submit --yes --wait

Stages (all reuse the tested asc_pipeline stages — no logic is duplicated here):
  1. load + validate input.json (hard-block on missing legal/DSA declarations)
  2. IN PARALLEL: manufacture (Agent-1 Content, Agent-2 Privacy, Agent-3 Normalizer)
     AND provision the app record (find it, or register the bundle ID + create it
     via the Iris backend, then read back) — provisioning hides under LLM latency
  3. shape into the three ASC resources
  4. deploy: validate -> push-API (idempotent reconcile) -> push-session
  5. STOP at the hard manual submit gate  (default)
     --submit  also creates the review submission (interactive confirm unless --yes)
     --wait    then polls appVersionState until READY_FOR_DISTRIBUTION

Exit codes: 0 ok · 2 input blocked · 3 manufacture halt · 4 deploy not done · 5 error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

from asc_pipeline.config import load_config
from asc_pipeline.execution.auth.session import SessionAuth
from asc_pipeline.execution.handlers import build_handlers
from asc_pipeline.execution.jobs import JobStore
from asc_pipeline.console_importer import load_input
from asc_pipeline.halt import ConsoleImportError, InputBlocked
from asc_pipeline.execution.jobs import Status
from asc_pipeline.orchestrator import (
    PipelineHalt,
    assess_progress,
    build_asc_client,
    resolve_iris_for_run,
    build_llm_client,
    deploy_stage,
    ensure_app_stage,
    job_succeeded,
    manufacture_stage,
    poll_until_ready,
    session_state_path,
    shape_stage,
    submit_stage,
)

log = logging.getLogger("run_pipeline")

EXIT_OK, EXIT_INPUT, EXIT_MANUFACTURE, EXIT_DEPLOY, EXIT_ERROR = 0, 2, 3, 4, 5


async def run(args: argparse.Namespace) -> int:
    cfg = load_config()
    logging.basicConfig(level=cfg.log_level, format="%(levelname)s %(name)s: %(message)s")

    # 1. Input validation (before any network / LLM call, before a job exists).
    #    Accepts either input format: a raw PipelineInput document or an
    #    ASC-console-shaped one (auto-detected and imported).
    try:
        pi, coverage = load_input(args.input)
    except InputBlocked as e:
        for f in e.findings:
            log.error("INPUT BLOCKED %s: %s", f.field, f.message)
        return EXIT_INPUT
    except ConsoleImportError as e:
        for p in e.problems:
            log.error("CONSOLE IMPORT BLOCKED: %s", p)
        return EXIT_INPUT
    for c in coverage:
        if c.status in ("unsupported", "ignored"):
            log.info("import %s: %s.%s — %s", c.status, c.section, c.field, c.detail)
    log.info("input valid: %s v%s", pi.app.bundle_id, pi.app.version_string)

    # Persist the aggregator's exact output — the same dict deploy consumes —
    # so every run leaves an inspectable record of what was (or would be) pushed.
    def _store(submission: dict) -> None:
        log.info("manufacture ok: %d listing(s), %d privacy usage(s)",
                 len(submission["listings"]), len(submission["privacyUsages"]))
        out_path = Path(args.output_dir) / f"{pi.app.bundle_id}-{pi.app.version_string}.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(submission, indent=2, ensure_ascii=False) + "\n")
        log.info("submission stored: %s", out_path)

    llm = build_llm_client(cfg)

    # 2. Dry run: manufacture + shape only, no Apple contact.
    if args.dry_run:
        try:
            submission = await manufacture_stage(
                llm, pi, cfg.llm_max_attempts, privacy_temperature=cfg.llm_temperature_privacy)
        except PipelineHalt as e:
            for r in e.reasons:
                log.error("MANUFACTURE HALT: %s", r)
            return EXIT_MANUFACTURE
        finally:
            await llm.aclose()
        _store(submission)
        plan = shape_stage(submission, pi)
        print(json.dumps({"submission": submission, "plan": plan}, indent=2))
        log.info("dry-run: manufacture + shape complete, no deploy")
        return EXIT_OK

    # 2+4a. Real run. validate_runtime() checks the .p8 exists. Manufacture
    # (LLM-bound) and app provisioning (REST/Iris-bound) share no data and run
    # concurrently, so provisioning adds no wall-clock for an existing app.
    cfg.validate_runtime()
    store = JobStore(cfg.job_db_path)
    asc = build_asc_client(cfg)
    try:
        # 4a. Ask App Store Connect where this version already is, and start from
        # there — an already-submitted version needs nothing, a READY_FOR_REVIEW
        # one only needs the submit, anything earlier runs the full flow. This is
        # what stops a re-run from redoing finished work.
        progress = await assess_progress(asc, pi.app.bundle_id, pi.app.platform,
                                         pi.app.version_string)
        log.info("App Store Connect: %s", progress.describe())

        async def _submit_if_gated(payload: dict) -> int:
            """Shared submit tail: honor the manual gate + confirmation, then submit."""
            if not args.submit:
                print(f"\nReady to submit. MANUAL SUBMIT GATE.\n"
                      f"Re-run to submit:\n"
                      f"    python run_pipeline.py --input {args.input} --submit --wait\n")
                return EXIT_OK
            if not args.yes:
                answer = input(
                    f"Submit {pi.app.bundle_id} v{pi.app.version_string} for App Review? type 'yes': "
                ).strip().lower()
                if answer != "yes":
                    log.info("submission cancelled by user")
                    return EXIT_OK
            submission_id, state = await submit_stage(
                asc, SimpleNamespace(payload=payload), wait=args.wait,
                interval=cfg.poll_interval_seconds, timeout=cfg.poll_timeout_seconds)
            log.info("review submission created: %s", submission_id)
            if state:
                log.info("appVersionState: %s", state)
            return EXIT_OK

        # Already submitted / in review / live: nothing to push or submit.
        if progress.entry == "DONE":
            log.info("version %s is %s — already submitted; nothing to do",
                     pi.app.version_string, progress.state)
            if args.wait and progress.version_id:
                state = await poll_until_ready(asc, progress.version_id,
                                               cfg.poll_interval_seconds, cfg.poll_timeout_seconds)
                log.info("appVersionState: %s", state)
            return EXIT_OK

        # Metadata already pushed and the version is READY_FOR_REVIEW: submit only,
        # skipping the LLM manufacture and the whole deploy.
        if progress.entry == "SUBMIT":
            return await _submit_if_gated({
                "app_id": progress.app_id, "version_id": progress.version_id,
                "plan": {"platform": pi.app.platform,
                         "version": {"versionString": pi.app.version_string}},
            })

        # Otherwise (FRESH / DEPLOY): full E2E. Manufacture (LLM-bound) and app
        # provisioning (REST/Iris-bound) share no data and run concurrently.
        session = SessionAuth(cfg.apple_id, session_state_path(cfg))
        iris = await resolve_iris_for_run(cfg, asc, pi)

        async def _deploy_once() -> object:
            submission, app_id = await asyncio.gather(
                manufacture_stage(llm, pi, cfg.llm_max_attempts,
                                  privacy_temperature=cfg.llm_temperature_privacy),
                ensure_app_stage(asc, iris, pi))
            _store(submission)
            plan = shape_stage(submission, pi)
            return await deploy_stage(plan, pi.app.bundle_id, store,
                                      build_handlers(asc, session),
                                      cfg.deploy_max_attempts_per_phase, app_id=app_id)

        try:
            job = await _deploy_once()
            # Terminal FAILED (retries exhausted) => drop the poisoned job and run
            # ONE fresh E2E. A HALTED job is a human gate (session/build/review) a
            # fresh run cannot clear, so it is reported below, not retried.
            if job.status is Status.FAILED:
                log.warning("deploy FAILED at %s (%s); dropping job %s and running one fresh E2E",
                            job.phase.value, job.last_error, job.id)
                store.delete(job.id)
                job = await _deploy_once()
        except PipelineHalt as e:
            for r in e.reasons:
                log.error("%s HALT: %s", e.stage.upper(), r)
            return EXIT_MANUFACTURE if e.stage == "manufacture" else EXIT_DEPLOY
        finally:
            if iris is not None:
                await iris.aclose()

        if not job_succeeded(job):
            log.error("DEPLOY %s at phase %s: %s", job.status.value, job.phase.value, job.last_error)
            log.error("fix the cause and re-run; it resumes from App Store Connect state (job %s)", job.id)
            return EXIT_DEPLOY
        log.info("deploy ok: job=%s version=%s", job.id, job.payload.get("version_id"))

        # 5. Manual submit gate, then submit.
        return await _submit_if_gated(store.get(job.id).payload)
    finally:
        await asc.aclose()
        await llm.aclose()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Run the entire ASC pipeline in one command.")
    p.add_argument("--input", required=True, help="path to input.json")
    p.add_argument("--output-dir", default="output",
                   help="folder for the stored submission JSON (default: output/)")
    p.add_argument("--dry-run", action="store_true", help="manufacture + shape only, no deploy")
    p.add_argument("--submit", action="store_true", help="also create the review submission after deploy")
    p.add_argument("--yes", action="store_true", help="skip the interactive submit confirmation")
    p.add_argument("--wait", action="store_true", help="poll appVersionState until READY_FOR_DISTRIBUTION")
    p.add_argument("--full", action="store_true",
                   help="the whole flow in one shot, no gate: create app + deploy + SUBMIT to "
                        "App Review + poll to READY. Non-interactive (implies --submit --yes --wait).")
    args = p.parse_args(argv)
    # --full is the single execution command: everything through submission, no
    # manual gate and no confirmation prompt.
    if args.full:
        args.submit = args.yes = args.wait = True
    try:
        return asyncio.run(run(args))
    except FileNotFoundError as e:
        log.error("%s", e)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
