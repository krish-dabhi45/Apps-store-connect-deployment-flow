"""Resume-a-job feature: the CLI `resume --job` and the dashboard /api/jobs +
/api/jobs/{id}/resume endpoints.

Resume must continue a halted deploy from its STORED plan (no re-manufacture),
rewinding through the idempotent phases and preserving the resolved app_id.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile

from asc_pipeline.execution.jobs import JobStore, Phase, Status
from asc_pipeline.orchestrator import _deploy_job_id, deploy_stage


def _halted_store():
    """A store holding one job halted at PUSH_SESSION, id = the deterministic
    deploy id (the exact shape the original error printed)."""
    plan = {"version": {"versionString": "1.0.0"}, "platform": "IOS", "manual_submit": True}
    bundle = "mv.caloriestracker.app"
    jid = _deploy_job_id(bundle, plan)
    db = tempfile.mktemp(suffix=".db")
    store = JobStore(db)
    store.create(jid, {"plan": plan, "bundle_id": bundle, "app_id": "APP123"})
    j = store.get(jid)
    j.phase, j.status, j.last_error = Phase.PUSH_SESSION, Status.HALTED, "human:privacy gate"
    store.save(j)
    return store, jid, plan, bundle, db


def test_deterministic_job_id_matches_error_string():
    plan = {"version": {"versionString": "1.0.0"}, "platform": "IOS"}
    assert _deploy_job_id("mv.caloriestracker.app", plan) == \
        "deploy:mv.caloriestracker.app:1.0.0:IOS"


def test_list_is_newest_first():
    db = tempfile.mktemp(suffix=".db")
    store = JobStore(db)
    store.create("a", {"plan": {}, "bundle_id": "x"})
    store.create("b", {"plan": {}, "bundle_id": "y"})
    store.get("a")  # touch order is by updated_at; b created last -> b first
    ids = [j.id for j in store.list()]
    os.unlink(db)
    assert ids[0] == "b" and set(ids) == {"a", "b"}


def test_resume_rewinds_and_completes_from_stored_plan():
    store, jid, plan, bundle, db = _halted_store()
    try:
        ran = []

        async def ok(job):
            ran.append(job.phase.value)

        handlers = {p: ok for p in (Phase.VALIDATE, Phase.PUSH_API, Phase.PUSH_SESSION)}
        job = asyncio.run(deploy_stage(plan, bundle, store, handlers, 3,
                                       job_id=jid, app_id="APP123"))
        # Rewound to the first phase, ran every idempotent phase, finished DONE.
        assert ran == ["VALIDATE", "PUSH_API", "PUSH_SESSION"]
        assert job.status is Status.DONE and job.phase is Phase.DONE
        assert job.payload["app_id"] == "APP123"   # preserved across resume
    finally:
        os.unlink(db)


def test_resume_of_failed_job_reenters():
    """A job that exhausted its retries is FAILED; resume must un-stick it, not
    return it as-is."""
    store, jid, plan, bundle, db = _halted_store()
    try:
        j = store.get(jid)
        j.status, j.attempt_count = Status.FAILED, 3
        store.save(j)

        async def ok(job):
            pass

        handlers = {p: ok for p in (Phase.VALIDATE, Phase.PUSH_API, Phase.PUSH_SESSION)}
        job = asyncio.run(deploy_stage(plan, bundle, store, handlers, 3, job_id=jid))
        assert job.status is Status.DONE
    finally:
        os.unlink(db)


def test_cli_resume_subcommand_is_wired():
    """`asc-pipeline resume --job` must be a real subcommand the parser accepts
    (not 'invalid choice') and must require --job."""
    env = os.environ.copy()
    from asc_pipeline.dashboard.server import PKG_ROOT
    env["PYTHONPATH"] = PKG_ROOT + (os.pathsep + env.get("PYTHONPATH", ""))
    with tempfile.TemporaryDirectory() as cwd:
        help_out = subprocess.run(
            [sys.executable, "-m", "asc_pipeline", "resume", "--help"],
            cwd=cwd, env=env, capture_output=True, text=True)
        assert help_out.returncode == 0 and "--job" in help_out.stdout
        # missing --job is a parse error (exit 2), proving the arg is required
        no_job = subprocess.run(
            [sys.executable, "-m", "asc_pipeline", "resume"],
            cwd=cwd, env=env, capture_output=True, text=True)
        assert no_job.returncode == 2 and "invalid choice" not in no_job.stderr


def test_api_jobs_lists_with_time_and_resumable_flag():
    from asc_pipeline.dashboard import server

    store, jid, plan, bundle, db = _halted_store()
    store.create("done-1", {"plan": {}, "bundle_id": "z"})
    d = store.get("done-1")
    d.status, d.phase = Status.DONE, Phase.DONE
    store.save(d)

    class Cfg:
        job_db_path = db

    orig = server.load_config
    server.load_config = lambda _p: Cfg()
    try:
        r = asyncio.run(server.api_jobs())
    finally:
        server.load_config = orig
        os.unlink(db)

    assert r["ok"]
    by_id = {j["id"]: j for j in r["jobs"]}
    assert by_id[jid]["resumable"] is True and by_id[jid]["status"] == "HALTED"
    assert by_id[jid]["phase"] == "PUSH_SESSION"
    assert by_id["done-1"]["resumable"] is False
    # execution time is rendered, not raw epoch
    assert "-" in by_id[jid]["updated_at"] and ":" in by_id[jid]["updated_at"]


if __name__ == "__main__":
    for fn in [v for k, v in dict(globals()).items() if k.startswith("test_")]:
        fn()
    print("OK")
