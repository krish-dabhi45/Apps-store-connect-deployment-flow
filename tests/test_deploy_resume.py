"""deploy_stage resume-or-fresh: a re-run of the SAME app+version must find the
prior job and continue it, not orphan it behind a fresh random id.

Regression for the audited gap: deploy_stage minted `job-<uuid>` every call and
store.create'd a new VALIDATE row, so the durable resume in phase_runner.run was
never reachable from `asc-pipeline run` / the dashboard.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.execution.jobs import JobStore, Phase, Status
from asc_pipeline.orchestrator import _deploy_job_id, deploy_stage, resume_deploy
from asc_pipeline.halt import RetriableError

PLAN = {"version": {"versionString": "1.0.0"}, "platform": "IOS", "skip_session": True}
BUNDLE = "com.acme.app"


def _handlers(record, fail_at=None):
    async def make(phase):
        async def h(job):
            record.append((phase, job.payload["plan"].get("marker")))
            if fail_at == phase:
                raise RetriableError(f"boom at {phase}")
        return h
    return {p: asyncio.run(make(p)) for p in (Phase.VALIDATE, Phase.PUSH_API, Phase.PUSH_SESSION)}


def _plan(**over):
    return {**PLAN, **over}


def _run(store, plan, record, fail_at=None, app_id="app-1"):
    return asyncio.run(deploy_stage(plan, BUNDLE, store, _handlers(record, fail_at),
                                    max_attempts_per_phase=3, app_id=app_id))


# ---- id is deterministic, not random -------------------------------------

def test_same_app_version_maps_to_the_same_id():
    a = _deploy_job_id(BUNDLE, _plan())
    b = _deploy_job_id(BUNDLE, _plan())
    assert a == b == "deploy:com.acme.app:1.0.0:IOS"


def test_different_version_is_a_different_job():
    assert _deploy_job_id(BUNDLE, _plan()) != _deploy_job_id(BUNDLE, _plan(version={"versionString": "1.1.0"}))


# ---- fresh when nothing prior --------------------------------------------

def test_first_run_creates_one_job_and_completes():
    store = JobStore()
    rec = []
    job = _run(store, _plan(marker="v1"), rec)
    assert job.status is Status.DONE
    assert [p for p, _ in rec] == [Phase.VALIDATE, Phase.PUSH_API, Phase.PUSH_SESSION]
    assert job.id == "deploy:com.acme.app:1.0.0:IOS"


# ---- resume a HALTED job at its phase, with refreshed plan ----------------

def test_rerun_of_a_halted_job_reapplies_from_the_start_with_fixed_input():
    store = JobStore()
    rec1 = []
    job = _run(store, _plan(marker="v1"), rec1, fail_at=Phase.PUSH_SESSION)
    assert job.status is Status.HALTED and job.phase is Phase.PUSH_SESSION

    # Re-run same app+version, input fixed (new marker). Reuses the row (same id)
    # but re-enters from the FIRST phase — so a fix that belongs to an earlier
    # phase (e.g. the subscription review screenshot pushed in PUSH_API) is
    # actually applied, instead of being skipped because the halt was later.
    rec2 = []
    job2 = _run(store, _plan(marker="v2"), rec2)
    assert job2.id == job.id
    assert job2.status is Status.DONE
    assert [p for p, _ in rec2] == [Phase.VALIDATE, Phase.PUSH_API, Phase.PUSH_SESSION]
    # PUSH_API re-ran with the refreshed plan (v2), not the stale v1.
    assert all(m == "v2" for _, m in rec2)


# ---- FAILED (attempts exhausted) is re-runnable, not stuck terminal -------

def test_rerun_revives_a_terminally_failed_job():
    store = JobStore()
    jid = _deploy_job_id(BUNDLE, _plan())
    # A prior run that exhausted its retries and is sitting terminal FAILED.
    store.create(jid, {"plan": _plan(marker="old"), "bundle_id": BUNDLE})
    j = store.get(jid)
    j.status, j.phase, j.attempt_count, j.last_error = (
        Status.FAILED, Phase.PUSH_API, 3, "RetriableError:boom")
    store.save(j)

    # Cause fixed -> re-run must clear the exhausted counter and finish, not
    # return the terminal FAILED as-is (phase_runner.run early-returns on FAILED).
    rec = []
    job2 = _run(store, _plan(marker="fixed"), rec)
    assert job2.id == jid and job2.status is Status.DONE
    assert Phase.PUSH_API in [p for p, _ in rec]
    assert all(m == "fixed" for _, m in rec)


# ---- DONE re-run re-applies current input from the start ------------------

def test_rerun_of_a_done_job_redeploys_from_the_start():
    store = JobStore()
    job = _run(store, _plan(marker="v1"), [])
    assert job.status is Status.DONE

    rec2 = []
    job2 = _run(store, _plan(marker="v2"), rec2)
    assert job2.id == job.id and job2.status is Status.DONE
    # rewound to VALIDATE so a changed input (e.g. a new subscription screenshot)
    # is re-pushed idempotently
    assert [p for p, _ in rec2] == [Phase.VALIDATE, Phase.PUSH_API, Phase.PUSH_SESSION]
    assert all(m == "v2" for _, m in rec2)


# ---- version_id recorded by a prior push survives a resume ----------------

def test_resume_preserves_recorded_version_id():
    store = JobStore()
    rec = []
    job = _run(store, _plan(marker="v1"), rec, fail_at=Phase.PUSH_SESSION)
    assert job.status is Status.HALTED and job.phase is Phase.PUSH_SESSION
    # simulate PUSH_API having recorded a version id on the row
    job.payload["version_id"] = "ver-42"
    store.save(job)

    job2 = _run(store, _plan(marker="v2"), [], app_id=None)
    assert job2.payload.get("version_id") == "ver-42"


# ---- resume_deploy continues AT the halted phase (does NOT rewind) ---------
# This is the difference between the dashboard's "Resume Job" (resume_deploy) and
# a fresh `run` (deploy_stage, which rewinds to re-apply input changes).

def test_resume_deploy_continues_from_halted_phase():
    store = JobStore()
    jid = _deploy_job_id(BUNDLE, _plan())
    store.create(jid, {"plan": _plan(), "bundle_id": BUNDLE, "app_id": "app-1"})
    j = store.get(jid)
    j.phase, j.status = Phase.PUSH_SESSION, Status.HALTED   # halted at the last phase
    store.save(j)

    ran = []

    async def ok(job):
        ran.append(job.phase.value)

    handlers = {p: ok for p in (Phase.VALIDATE, Phase.PUSH_API, Phase.PUSH_SESSION)}
    job = asyncio.run(resume_deploy(jid, store, handlers, 3))
    assert ran == ["PUSH_SESSION"]                         # earlier phases NOT repeated
    assert job.status is Status.DONE and job.phase is Phase.DONE


def test_resume_deploy_unsticks_a_failed_job_at_its_phase():
    store = JobStore()
    jid = _deploy_job_id(BUNDLE, _plan())
    store.create(jid, {"plan": _plan(), "bundle_id": BUNDLE})
    j = store.get(jid)
    j.phase, j.status, j.attempt_count = Phase.PUSH_API, Status.FAILED, 3
    store.save(j)

    ran = []

    async def ok(job):
        ran.append(job.phase.value)

    handlers = {p: ok for p in (Phase.VALIDATE, Phase.PUSH_API, Phase.PUSH_SESSION)}
    job = asyncio.run(resume_deploy(jid, store, handlers, 3))
    assert ran == ["PUSH_API", "PUSH_SESSION"]             # re-entered at PUSH_API
    assert job.status is Status.DONE


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
