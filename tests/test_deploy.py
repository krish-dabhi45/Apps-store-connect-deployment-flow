"""Offline tests for the durable job store + phase state machine (sqlite, no network)."""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.execution.asc_client import AscApiError
from asc_pipeline.execution.jobs import Job, JobStore, Phase, Status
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


def test_non_retriable_4xx_halts_on_first_hit_no_retry_burn():
    """ROOT taxonomy fix: a deterministic 4xx (retriable=False) must HALT on the
    FIRST attempt — never burn the 3-attempt budget on a request that returns the
    identical answer every time. This is the class fix that makes every conflict /
    client error across ALL write sites safe, not one scenario."""
    from asc_pipeline.execution.asc_client import AscApiError

    store = JobStore()
    store.create("j4xx", {})
    calls = {"n": 0}

    async def ok(job):
        pass

    async def conflict(job):
        calls["n"] += 1
        raise AscApiError(409, '{"errors":[{"detail":"already exists"}]}')

    handlers = {Phase.VALIDATE: ok, Phase.PUSH_API: conflict, Phase.PUSH_SESSION: ok}
    # Even re-invoking the runner (as a resume loop would) must not accumulate
    # attempts on a 4xx — it stays HALTED at attempt 0, never FAILED.
    for _ in range(5):
        job = asyncio.run(run("j4xx", store, handlers))
    assert job.status is Status.HALTED and job.phase is Phase.PUSH_API
    assert job.attempt_count == 0            # NOT burned to FAILED
    assert "already exists" in job.last_error


def test_retriable_5xx_still_retries_to_failed():
    """The other half: a transient 5xx (retriable=True) keeps the retry-then-FAIL
    behaviour, so a genuine Apple outage is not turned into a one-shot halt."""
    from asc_pipeline.execution.asc_client import AscApiError

    store = JobStore()
    store.create("j5xx", {})

    async def ok(job):
        pass

    async def server_error(job):
        raise AscApiError(503, "service unavailable")

    handlers = {Phase.VALIDATE: ok, Phase.PUSH_API: server_error, Phase.PUSH_SESSION: ok}
    for _ in range(3):
        job = asyncio.run(run("j5xx", store, handlers))
    assert job.status is Status.FAILED and job.attempt_count == 3


def test_unknown_exception_without_flag_still_retries():
    """An exception with no `retriable` attribute (a network blip, a stray bug)
    keeps the conservative default: retried, not halted — so the 4xx change did
    not accidentally make every error a one-shot halt."""
    store = JobStore()
    store.create("junk", {})

    async def ok(job):
        pass

    async def blip(job):
        raise ConnectionError("read timeout")

    handlers = {Phase.VALIDATE: ok, Phase.PUSH_API: blip, Phase.PUSH_SESSION: ok}
    job = asyncio.run(run("junk", store, handlers))
    assert job.status is Status.HALTED and job.attempt_count == 1   # counted, will retry


def test_ascapierror_retriable_flag_by_status():
    from asc_pipeline.execution.asc_client import AscApiError
    assert AscApiError(429, "").retriable is True
    assert AscApiError(503, "").retriable is True
    assert AscApiError(500, "").retriable is True
    assert AscApiError(409, "").retriable is False
    assert AscApiError(403, "").retriable is False
    assert AscApiError(400, "").retriable is False
    assert AscApiError(404, "").retriable is False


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


def test_new_app_input_publishes_standard_privacy_label_end_to_end():
    """The fleet guarantee, proven through the production path: a raw input.json
    that says NOTHING about privacy and NOTHING about deploy options must end a
    deploy run with the standard App Privacy label published — validate_input →
    orchestrator.shape_stage → durable sqlite JobStore → phase_runner →
    the REAL push_session_handler. Only the Iris HTTP client is faked; the
    records asserted are the exact POST bodies Apple would receive, and the
    label must end published (set_data_usage_published True)."""
    from asc_pipeline.execution import push_session
    from asc_pipeline.input_validator import validate_input
    from asc_pipeline.orchestrator import deploy_stage, shape_stage

    raw = {
        "app": {"bundle_id": "com.beetonz.newapp", "sku": "S-NEW",
                "primary_category": "UTILITIES", "version_string": "1.0",
                "copyright": "2026 Beetonz", "primary_locale": "en-US"},
        "concept": {"pitch": "A new app."},
        "legal": {"uses_non_exempt_encryption": False,
                  "content_rights_declaration": "DOES_NOT_USE_THIRD_PARTY_CONTENT",
                  "dsa_trader_status_confirmed": True},
        # deliberately: no "privacy" key, no "deploy" key
    }
    pi = validate_input(raw)
    # The privacy phase must be ON by default — an omitted deploy block may not
    # silently skip it.
    assert pi.deploy.skip_session is False

    submission = {"bundle_id": pi.app.bundle_id, "sku": pi.app.sku,
                  "versionString": "1.0", "copyright": "2026 Beetonz", "listings": []}
    plan = shape_stage(submission, pi)

    calls = {"deleted": [], "created": [], "published": None}

    class FakeIrisClient:
        def __init__(self, cookie):
            assert cookie == "COOKIE"

        async def list_data_usages(self, app_id):
            assert app_id == "APP123"
            return [
                # a pre-existing record outside the label must be wiped
                ("stale-usage-1", ("NAME", "APP_FUNCTIONALITY", "DATA_LINKED_TO_YOU")),
                # a record already matching the label must be left alone (Apple
                # 409s deletes of tracking records once a binary declares ATT)
                ("keep-1", ("DEVICE_ID", "THIRD_PARTY_ADVERTISING", "DATA_USED_TO_TRACK_YOU")),
            ]

        async def delete_data_usage(self, usage_id):
            calls["deleted"].append(usage_id)

        async def create_data_usage(self, app_id, category_id, purpose_id, protection_id):
            assert app_id == "APP123"
            calls["created"].append((category_id, purpose_id, protection_id))

        async def data_usage_publish_state(self, app_id):
            return ("pub-state-1", False)

        async def set_data_usage_published(self, state_id, published):
            assert state_id == "pub-state-1"
            calls["published"] = published

        async def aclose(self):
            pass

    class FakeSession:
        state_path = None

        def cookie_header(self):
            return "COOKIE"

    async def ok(job):
        pass

    real_iris = push_session.IrisClient
    push_session.IrisClient = FakeIrisClient
    try:
        store = JobStore()
        handlers = {
            Phase.VALIDATE: ok,   # network-free stand-ins for the earlier phases;
            Phase.PUSH_API: ok,   # PUSH_SESSION below is the real handler
            Phase.PUSH_SESSION: lambda job: push_session.push_session_handler(job, FakeSession()),
        }
        job = asyncio.run(deploy_stage(plan, pi.app.bundle_id, store, handlers,
                                       max_attempts_per_phase=1, app_id="APP123"))
    finally:
        push_session.IrisClient = real_iris

    assert job.status is Status.DONE and job.phase is Phase.DONE
    assert calls["deleted"] == ["stale-usage-1"]   # and never "keep-1"
    assert set(calls["created"]) == {
        ("DEVICE_ID", "ANALYTICS", "DATA_NOT_LINKED_TO_YOU"),
        ("DEVICE_ID", "ANALYTICS", "DATA_USED_TO_TRACK_YOU"),
        ("DEVICE_ID", "THIRD_PARTY_ADVERTISING", "DATA_NOT_LINKED_TO_YOU"),
        # (DEVICE_ID, THIRD_PARTY_ADVERTISING, DATA_USED_TO_TRACK_YOU) already
        # exists as keep-1, so it must NOT be re-POSTed
        ("ADVERTISING_DATA", "ANALYTICS", "DATA_LINKED_TO_YOU"),
        ("ADVERTISING_DATA", "ANALYTICS", "DATA_USED_TO_TRACK_YOU"),
        ("ADVERTISING_DATA", "THIRD_PARTY_ADVERTISING", "DATA_LINKED_TO_YOU"),
        ("ADVERTISING_DATA", "THIRD_PARTY_ADVERTISING", "DATA_USED_TO_TRACK_YOU"),
        ("PERFORMANCE_DATA", "THIRD_PARTY_ADVERTISING", "DATA_NOT_LINKED_TO_YOU"),
        ("PERFORMANCE_DATA", "ANALYTICS", "DATA_NOT_LINKED_TO_YOU"),
    }
    assert calls["published"] is True


def test_push_skips_undeletable_tracking_record():
    """Apple refuses to DELETE a tracking-protected usage record once a binary
    with NSUserTrackingUsageDescription exists (409 'Your app indicates that
    you track users.' — fastlane #19781). The push must skip that record and
    still publish, not halt the deploy."""
    from asc_pipeline.execution import push_session
    from asc_pipeline.execution.iris_client import IrisApiError

    calls = {"created": [], "published": None}

    class FakeIris:
        def __init__(self, cookie):
            pass

        async def list_data_usages(self, app_id):
            # stale tracking record NOT in the target label
            return [("t1", ("USER_ID", "THIRD_PARTY_ADVERTISING", "DATA_USED_TO_TRACK_YOU"))]

        async def delete_data_usage(self, usage_id):
            raise IrisApiError(
                409, '{"errors": [{"detail": "Your app indicates that you track users."}]}')

        async def create_data_usage(self, app_id, category_id, purpose_id, protection_id):
            calls["created"].append((category_id, purpose_id, protection_id))

        async def data_usage_publish_state(self, app_id):
            return ("ps-1", False)

        async def set_data_usage_published(self, state_id, published=True):
            calls["published"] = published

        async def aclose(self):
            pass

    real_iris = push_session.IrisClient
    push_session.IrisClient = FakeIris
    try:
        asyncio.run(push_session._push_usages(
            "COOKIE", "APP123",
            [("DEVICE_ID", "THIRD_PARTY_ADVERTISING", "DATA_USED_TO_TRACK_YOU")]))
    finally:
        push_session.IrisClient = real_iris

    assert calls["created"] == [("DEVICE_ID", "THIRD_PARTY_ADVERTISING", "DATA_USED_TO_TRACK_YOU")]
    assert calls["published"] is True


def test_privacy_push_converges_when_iris_omits_relationship_linkage():
    """The live arruler/caloriestracker halt: Iris returned records WITHOUT
    relationship linkage, so every existing triple parsed (None, None, None) and
    the diff saw nothing as present -> it deleted what it could and re-created the
    rest. One delete was refused (tracking, 409) and one re-create answered 409
    'already exists'. Both are the desired end state, so the push must ride
    through and PUBLISH rather than halt."""
    from asc_pipeline.execution import push_session
    from asc_pipeline.execution.iris_client import IrisApiError

    kept = ("DEVICE_ID", "ANALYTICS", "DATA_USED_TO_TRACK_YOU")
    target = [kept, ("DEVICE_ID", "ANALYTICS", "DATA_NOT_LINKED_TO_YOU"),
              ("ADVERTISING_DATA", "ANALYTICS", "DATA_LINKED_TO_YOU")]
    calls = {"deleted": [], "created": [], "published": None}

    def err(status, detail):
        return IrisApiError(status, '{"errors": [{"detail": "%s"}]}' % detail)

    class FakeIris:
        def __init__(self, cookie):
            pass

        async def list_data_usages(self, app_id):
            return [("u1", (None, None, None)), ("u2", (None, None, None)),
                    ("u3", (None, None, None))]           # linkage missing on all

        async def delete_data_usage(self, usage_id):
            if usage_id == "u3":
                raise err(409, "Your app indicates that you track users.")
            calls["deleted"].append(usage_id)

        async def create_data_usage(self, app_id, c, p, prot):
            if (c, p, prot) == kept:
                raise err(409, "A data usage with category DEVICE_ID, purpose "
                               "ANALYTICS and data protection DATA_USED_TO_TRACK_YOU "
                               "already exists.")
            calls["created"].append((c, p, prot))

        async def data_usage_publish_state(self, app_id):
            return ("ps-1", False)

        async def set_data_usage_published(self, state_id, published=True):
            calls["published"] = published

        async def aclose(self):
            pass

    real_iris = push_session.IrisClient
    push_session.IrisClient = FakeIris
    try:
        asyncio.run(push_session._push_usages("COOKIE", "APP123", target))
    finally:
        push_session.IrisClient = real_iris

    assert calls["deleted"] == ["u1", "u2"]                # what Apple allowed
    assert set(calls["created"]) == set(target) - {kept}   # kept conflicted -> present
    assert calls["published"] is True                      # and it PUBLISHED


# ---------------------------------------------------------------------------
# push_api_handler branch behaviour (version state + product conflicts).
# A fake AscClient: every unlisted method is an async no-op; the ones that drive
# the branch under test are scripted per test.
# ---------------------------------------------------------------------------
class _FakeAsc:
    def __init__(self, **scripted):
        self.__dict__.update(scripted)
        self.created_version = False
        self.reconciled = []

    def __getattr__(self, name):
        async def noop(*a, **kw):
            return None
        return noop

    async def find_app_id(self, bundle_id):
        return "APP"

    async def primary_app_info_id(self, app_id):
        return "info-1"

    async def app_info_localizations(self, info_id):
        return {}

    async def version_localizations(self, version_id):
        return {}

    async def create_version_localization(self, version_id, loc, attrs):
        return ("vl-1", {})

    async def upsert_review_details(self, *a, **kw):
        return True

    async def reconcile(self, rtype, rid, *a, **kw):
        self.reconciled.append(rtype)
        return "skipped"

    async def editable_version_id(self, app_id, platform):
        return self.__dict__.get("editable")

    async def find_version_by_string(self, app_id, platform, vs):
        return self.__dict__.get("by_string")

    async def create_version(self, app_id, platform, vs):
        self.created_version = True
        return ("v-new", {"versionString": vs})


_VER_PLAN = {"bundle_id": "com.acme.app", "platform": "IOS",
             "content_rights_declaration": "DOES_NOT_USE_THIRD_PARTY_CONTENT",
             "app_info_localizations": {}, "version_localizations": {"en-US": {"description": "d"}},
             "version": {"versionString": "1.0.0", "copyright": "2026 Acme"}}


def _run_push(client, plan=_VER_PLAN):
    job = Job("j", Phase.VALIDATE, Status.PENDING, 0, None, {"plan": dict(plan), "app_id": "APP"}, 0.0)
    asyncio.run(push_api_handler(job, client))
    return client


def test_version_editable_is_reconciled_not_created():
    c = _run_push(_FakeAsc(editable=("v-edit", {"versionString": "1.0.0"})))
    assert c.created_version is False and "appStoreVersions" in c.reconciled


def test_version_absent_is_created():
    c = _run_push(_FakeAsc(editable=None, by_string=None))
    assert c.created_version is True and "appStoreVersions" in c.reconciled


def test_version_frozen_is_skipped_not_created():
    """The live caloriestracker case: 1.0.0 exists in WAITING_FOR_REVIEW. The
    deploy must NOT create it (that 409s) and must NOT PATCH its frozen metadata —
    it is a graceful no-op that lets the deploy complete."""
    c = _run_push(_FakeAsc(editable=None,
                           by_string=("v-locked", {"appStoreState": "WAITING_FOR_REVIEW"})))
    assert c.created_version is False and "appStoreVersions" not in c.reconciled


def test_product_create_409_is_non_retriable_so_runner_halts_clean():
    """A product create that 409s (id taken in another app) surfaces as a
    NON-retriable AscApiError, so the phase runner halts on the first hit instead
    of retrying a request that returns the identical answer."""
    class Taken(_FakeAsc):
        async def find_in_app_purchase(self, app_id, pid):
            return None
        async def create_in_app_purchase(self, *a):
            raise AscApiError(409, '{"errors":[{"detail":"This product ID has already been used"}]}')

    plan = {**_VER_PLAN, "editable": ("v-1", {}),
            "products": {"base_territory": "USA", "in_app_purchases": [
                {"name": "Coins", "product_id": "com.other.coins",
                 "type": "CONSUMABLE", "price": "0.99"}]}}
    client = Taken(editable=("v-1", {"versionString": "1.0.0"}))
    try:
        _run_push(client, plan)
        assert False, "expected AscApiError"
    except AscApiError as e:
        assert e.status == 409 and e.retriable is False


def test_every_shipped_example_runs_the_privacy_phase():
    """Fleet policy enforced over the real input files: no example may opt out of
    the App Privacy phase. A new input added with skip_session: true (or relying
    on an old default) fails this test instead of silently deploying label-less."""
    from asc_pipeline.console_importer import load_input

    examples = sorted((Path(__file__).resolve().parents[1] / "examples").glob("*.json"))
    assert examples, "examples/ is empty"
    for path in examples:
        pi, _ = load_input(path)
        assert pi.deploy.skip_session is False, \
            f"{path.name} would skip the App Privacy phase"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")


# ---------------------------------------------------------------------------
# Display-name 409 ladder: the store name Apple 409s as a global duplicate falls
# through to the manufactured fallback, then to the reserved brand (which Apple
# already accepted at app creation, so it can never 409).
# ---------------------------------------------------------------------------
def _dup_409():
    return AscApiError(409, json.dumps({"errors": [{
        "code": "ENTITY_ERROR.ATTRIBUTE.INVALID.DUPLICATE.DIFFERENT_ACCOUNT",
        "detail": "The app name you entered is already being used."}]}))


class _NameLadderAsc(_FakeAsc):
    """appInfoLocalization reconcile 409s DUPLICATE for any name in `taken`;
    records the name that finally stuck."""
    def __init__(self, taken, err=_dup_409):
        super().__init__()
        self._taken, self._err = set(taken), err
        self.applied_name = None

    async def app_info_localizations(self, info_id):
        return {"en-US": ("loc-1", {"name": "Cleeno Storage Cleaner"})}   # reserved brand, live

    async def reconcile(self, rtype, rid, *a, **kw):
        if rtype == "appInfoLocalizations":
            name = a[0]["name"]
            if name in self._taken:
                raise self._err()
            self.applied_name = name
            return "ok"
        return "skipped"


_NAME_PLAN = {**_VER_PLAN,
              "app_info_localizations": {"en-US": {"name": "Photo Cleaner", "subtitle": "s"}},
              "app_name_fallbacks": {"en-US": ["Cleeno Duplicate Finder"]}}


def test_is_name_duplicate_reads_the_apple_code():
    assert _dup_409().is_name_duplicate()
    assert not AscApiError(409, json.dumps({"errors": [{"code": "ENTITY_ERROR.RELATIONSHIP.INVALID"}]})).is_name_duplicate()
    assert not AscApiError(400, "").is_name_duplicate()


def test_duplicate_name_falls_back_to_the_manufactured_alt():
    c = _run_push(_NameLadderAsc(taken={"Photo Cleaner"}), _NAME_PLAN)
    assert c.applied_name == "Cleeno Duplicate Finder"


def test_duplicate_name_and_alt_fall_back_to_the_reserved_brand():
    c = _run_push(_NameLadderAsc(taken={"Photo Cleaner", "Cleeno Duplicate Finder"}), _NAME_PLAN)
    assert c.applied_name == "Cleeno Storage Cleaner"   # the live name, guaranteed unique


def test_a_non_duplicate_conflict_still_propagates():
    other = lambda: AscApiError(409, json.dumps({"errors": [{"code": "STATE_ERROR"}]}))
    try:
        _run_push(_NameLadderAsc(taken={"Photo Cleaner"}, err=other), _NAME_PLAN)
        assert False, "a non-duplicate 409 must not be swallowed by the name ladder"
    except AscApiError as e:
        assert e.status == 409 and not e.is_name_duplicate()
