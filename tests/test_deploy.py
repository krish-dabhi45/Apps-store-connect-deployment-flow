"""Offline tests for the durable job store + phase state machine (sqlite, no network)."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.execution.jobs import JobStore, Phase, Status
from asc_pipeline.execution.phase_runner import run
from asc_pipeline.execution.push_api import push_api_handler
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


def test_missing_app_is_a_human_gate_not_a_retriable_error():
    """The ASC public API cannot create an app record, so an unknown bundleId
    never resolves by retrying — it must halt as a human gate (no attempt burned,
    stays HALTED rather than exhausting to FAILED), and resume once the app
    exists. Verified against push_api_handler directly, then through the runner."""

    class NoAppClient:
        async def find_app_id(self, bundle_id):
            return None

    async def direct():
        job_store = JobStore()
        job_store.create("napp", {"plan": {"bundle_id": "com.acme.ghost"}})
        job = job_store.get("napp")
        try:
            await push_api_handler(job, NoAppClient())
            assert False, "expected HaltForHuman"
        except HaltForHuman as e:
            assert "com.acme.ghost" in str(e)
            assert not isinstance(e, RetriableError)

    asyncio.run(direct())

    # Through the runner: HALTED at PUSH_API, attempt NOT counted, and re-running
    # three times never flips it to FAILED (unlike a RetriableError would).
    store = JobStore()
    store.create("napp2", {"plan": {"bundle_id": "com.acme.ghost"}})

    async def ok(job):
        pass

    async def missing_app(job):
        await push_api_handler(job, NoAppClient())

    handlers = {Phase.VALIDATE: ok, Phase.PUSH_API: missing_app, Phase.PUSH_SESSION: ok}
    for _ in range(3):
        job = asyncio.run(run("napp2", store, handlers))
    assert job.status is Status.HALTED and job.phase is Phase.PUSH_API
    assert job.attempt_count == 0


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")
