"""Offline tests for the durable job store + phase state machine (sqlite, no network)."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.execution.jobs import JobStore, Phase, Status
from asc_pipeline.execution.phase_runner import run
from asc_pipeline.halt import HaltForHuman, RetriableError


def _handlers(record):
    async def ok(job):
        record.append(job.phase)
    return {Phase.VALIDATE: ok, Phase.PUSH_API: ok, Phase.PUSH_SESSION: ok}


def test_full_run_to_done():
    store = JobStore()
    store.create("j1", {"bundle_id": "com.acme"})
    seen = []
    job = asyncio.run(run("j1", store, _handlers(seen)))
    assert job.status is Status.DONE and job.phase is Phase.DONE
    assert seen == [Phase.VALIDATE, Phase.PUSH_API, Phase.PUSH_SESSION]


def test_skip_session():
    # Skipping is the handler's job: push_session returns early on skip_session,
    # mirroring the real push_session_handler.
    store = JobStore()
    store.create("j2", {"plan": {"skip_session": True}})
    seen = []

    async def ok(job):
        seen.append(job.phase)

    async def maybe_session(job):
        if job.payload["plan"].get("skip_session"):
            return
        seen.append(job.phase)

    handlers = {Phase.VALIDATE: ok, Phase.PUSH_API: ok, Phase.PUSH_SESSION: maybe_session}
    job = asyncio.run(run("j2", store, handlers))
    assert job.status is Status.DONE
    assert Phase.PUSH_SESSION not in seen


def test_halt_then_resume_reenters_failed_phase():
    store = JobStore()
    store.create("j3", {})
    calls = {"push_api": 0}

    async def ok(job):
        pass

    async def flaky_push(job):
        calls["push_api"] += 1
        if calls["push_api"] == 1:
            raise RetriableError("429 from Apple")

    handlers = {Phase.VALIDATE: ok, Phase.PUSH_API: flaky_push, Phase.PUSH_SESSION: ok}

    job = asyncio.run(run("j3", store, handlers))
    assert job.status is Status.HALTED and job.phase is Phase.PUSH_API
    assert job.attempt_count == 1

    # resume — re-enters PUSH_API, succeeds, runs on to DONE
    job = asyncio.run(run("j3", store, handlers))
    assert job.status is Status.DONE
    assert calls["push_api"] == 2  # validate was NOT re-run; push_api retried


def test_attempts_exhaust_to_failed():
    store = JobStore()
    store.create("j4", {})

    async def ok(job):
        pass

    async def always_fail(job):
        raise RetriableError("persistent")

    handlers = {Phase.VALIDATE: ok, Phase.PUSH_API: always_fail, Phase.PUSH_SESSION: ok}
    for _ in range(3):
        job = asyncio.run(run("j4", store, handlers))
    assert job.status is Status.FAILED
    assert job.attempt_count == 3


def test_human_halt_not_counted():
    store = JobStore()
    store.create("j5", {})

    async def ok(job):
        pass

    async def session_expired(job):
        raise HaltForHuman("session cookie expired")

    handlers = {Phase.VALIDATE: ok, Phase.PUSH_API: ok, Phase.PUSH_SESSION: session_expired}
    job = asyncio.run(run("j5", store, handlers))
    assert job.status is Status.HALTED and job.phase is Phase.PUSH_SESSION
    assert job.attempt_count == 0  # human gate, not an attempt


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")
