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
     --submit  also creates the review submission (interactive confirm unless --yes),
               then STOPS with a success banner — the app is UNDER REVIEW (Apple's
               review takes days-to-weeks; the tool never waits it out)
     --wait    wait for the uploaded build to finish PROCESSING before submitting
               (does not wait for Apple's review)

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
from asc_pipeline.halt import ConsoleImportError, InputBlocked, install_sigint_hard_exit
from asc_pipeline.execution.jobs import Status
from asc_pipeline.orchestrator import (
    PipelineHalt,
    assess_progress,
    build_asc_client,
    resolve_iris_for_run,
    build_manufacture_clients,
    close_llm,
    deploy_stage,
    ensure_app_stage,
    job_succeeded,
    build_aso_engine,
    manufacture_stage,
    review_submit_blockers,
    session_state_path,
    shape_stage,
    submit_stage,
)

log = logging.getLogger("run_pipeline")

EXIT_OK, EXIT_INPUT, EXIT_MANUFACTURE, EXIT_DEPLOY, EXIT_ERROR = 0, 2, 3, 4, 5


def _report_submitted(pi, submission_id: str | None, state: str | None,
                      *, already: bool = False) -> None:
    """Print the terminal success banner for a review submission and return — the
    run is DONE. The app is in Apple's review queue; approval and going live are
    Apple's to do (a few days to ~2-3 weeks), so the tool never blocks on them."""
    bar = "=" * 66
    head = ("App already submitted — nothing to do."
            if already else "Deployment completed successfully.")
    lines = [
        "", bar, f"[OK] {head}",
        f"     App:      {pi.app.name}  (v{pi.app.version_string}, {pi.app.bundle_id})",
        f"     Status:   submitted to App Review — now UNDER REVIEW"
        + (f"  [{state}]" if state else ""),
    ]
    if submission_id:
        lines.append(f"     Review submission id: {submission_id}")
    lines += [
        "     Apple's review typically takes a few days to ~2-3 weeks. You'll get",
        "     an email when it's approved; it then goes live per your release setting.",
        bar, "",
    ]
    print("\n".join(lines))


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


async def run(args: argparse.Namespace) -> int:
    cfg = _load_config_or_exit()
    if cfg is None:
        return EXIT_ERROR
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

    # Default the App Review contact phone from config (APPLE_REVIEW_CONTACT_PHONE)
    # when the input omits it — the same contact for every app, set once. An input
    # that provides its own phone still wins. Applied before the precheck and before
    # shaping, so both the guard and the deploy push see the effective value.
    if not pi.review.contact_phone and cfg.apple_review_contact_phone:
        pi.review.contact_phone = cfg.apple_review_contact_phone
        log.info("review.contact_phone defaulted from APPLE_REVIEW_CONTACT_PHONE")

    # Submit-intent precheck: a submission needs a complete App Review contact
    # (Apple requires the phone, in +country-code form). Catch it here — before any
    # LLM or Apple call — so an incomplete input fails in a second naming the exact
    # field, instead of after a full manufacture + deploy that then halts at submit.
    if args.submit or args.full:
        blockers = review_submit_blockers(pi.review.model_dump())
        if blockers:
            for b in blockers:
                log.error("SUBMIT PRECHECK: %s", b)
            log.error("fill the field(s) above in %s, then re-run", args.input)
            return EXIT_INPUT

    # Persist the aggregator's exact output — the same dict deploy consumes —
    # so every run leaves an inspectable record of what was (or would be) pushed.
    def _store(submission: dict) -> None:
        log.info("manufacture ok: %d listing(s), %d privacy usage(s)",
                 len(submission["listings"]), len(submission["privacyUsages"]))
        out_path = Path(args.output_dir) / f"{pi.app.bundle_id}-{pi.app.version_string}.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(submission, indent=2, ensure_ascii=False) + "\n")
        log.info("submission stored: %s", out_path)

    llm, aso_llm = build_manufacture_clients(cfg)
    # Agent-4's engine (None when ASO_ENABLED=0). Built once per run: it holds no
    # sockets between calls, so there is nothing to close on a halt path.
    aso = build_aso_engine(cfg)

    # 2. Dry run: manufacture + shape only, no Apple contact.
    if args.dry_run:
        try:
            submission = await manufacture_stage(
                llm, pi, cfg.llm_max_attempts, privacy_temperature=cfg.llm_temperature_privacy,
                aso=aso, aso_temperature=cfg.llm_temperature_aso,
                aso_client=aso_llm)
        except PipelineHalt as e:
            for r in e.reasons:
                log.error("MANUFACTURE HALT: %s", r)
            return EXIT_MANUFACTURE
        finally:
            await close_llm(llm, aso_llm)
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
            _report_submitted(pi, submission_id, state)
            return EXIT_OK

        # Already submitted / in review / live: nothing to push or submit. Report
        # and stop — the app is in Apple's hands; we do not wait out the review.
        if progress.entry == "DONE":
            _report_submitted(pi, None, progress.state, already=True)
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
                                  privacy_temperature=cfg.llm_temperature_privacy,
                                  aso=aso, aso_temperature=cfg.llm_temperature_aso,
                                  aso_client=aso_llm),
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
        await close_llm(llm, aso_llm)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Run the entire ASC pipeline in one command.")
    p.add_argument("--input", required=True, help="path to input.json")
    p.add_argument("--output-dir", default="output",
                   help="folder for the stored submission JSON (default: output/)")
    p.add_argument("--dry-run", action="store_true", help="manufacture + shape only, no deploy")
    p.add_argument("--submit", action="store_true", help="also create the review submission after deploy")
    p.add_argument("--yes", action="store_true", help="skip the interactive submit confirmation")
    p.add_argument("--wait", action="store_true",
                   help="wait for the uploaded build to finish processing before submitting "
                        "(does NOT wait for Apple's review, which takes days-to-weeks)")
    p.add_argument("--full", action="store_true",
                   help="the whole flow in one shot, no gate: create app + deploy + SUBMIT to "
                        "App Review, then STOP with the 'under review' banner. Non-interactive "
                        "(implies --submit --yes --wait).")
    install_sigint_hard_exit()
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
