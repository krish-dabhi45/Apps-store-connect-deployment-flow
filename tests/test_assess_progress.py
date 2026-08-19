"""Tests for App Store Connect progress introspection — the 'start from where
ASC says we are' logic that skips finished work on a re-run, plus version_for
(the raw read behind it) and JobStore.delete (drop-on-terminal-FAILED)."""

import asyncio
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.execution.asc_client import AscClient
from asc_pipeline.execution.auth.jwt_token import JWTConfig, TokenProvider
from asc_pipeline.execution.jobs import JobStore
from asc_pipeline.orchestrator import assess_progress

from tests.throwaway_key import throwaway_p256_path

THROWAWAY = throwaway_p256_path()


class FakeAsc:
    """Minimal stand-in exposing only what assess_progress calls."""
    def __init__(self, app_id, version):
        self._app_id, self._version = app_id, version
    async def find_app_id(self, bundle_id):
        return self._app_id
    async def version_for(self, app_id, platform, version_string):
        return self._version


def _assess(app_id, version):
    return asyncio.run(assess_progress(FakeAsc(app_id, version), "com.x", "IOS", "1.0"))


# ---- classification --------------------------------------------------------

def test_no_app_is_fresh():
    p = _assess(None, None)
    assert p.entry == "FRESH" and p.app_id is None


def test_app_without_version_is_deploy():
    p = _assess("app1", None)
    assert p.entry == "DEPLOY" and p.app_id == "app1" and p.version_id is None


def test_editable_version_is_deploy():
    for state in ("PREPARE_FOR_SUBMISSION", "REJECTED", "DEVELOPER_REJECTED",
                  "METADATA_REJECTED", "INVALID_BINARY"):
        p = _assess("app1", ("ver1", state))
        assert p.entry == "DEPLOY", state
        assert p.version_id == "ver1"


def test_ready_for_review_is_submit_only():
    p = _assess("app1", ("ver1", "READY_FOR_REVIEW"))
    assert p.entry == "SUBMIT" and p.version_id == "ver1"


def test_in_flight_states_are_done():
    for state in ("WAITING_FOR_REVIEW", "IN_REVIEW", "PENDING_APPLE_RELEASE",
                  "PENDING_DEVELOPER_RELEASE", "PROCESSING_FOR_DISTRIBUTION",
                  "READY_FOR_DISTRIBUTION", "ACCEPTED", "WAITING_FOR_EXPORT_COMPLIANCE",
                  "REPLACED_WITH_NEW_VERSION"):
        p = _assess("app1", ("ver1", state))
        assert p.entry == "DONE", state


def test_unknown_state_falls_back_to_deploy():
    # A state not in any bucket must not silently become DONE (which would skip a
    # submit that never happened) — the safe classification is DEPLOY.
    p = _assess("app1", ("ver1", "SOME_FUTURE_STATE"))
    assert p.entry == "DEPLOY"


# ---- version_for (the raw read) --------------------------------------------

def _client(handler):
    cfg = JWTConfig.from_p8_file("9S4458AWD8", "iss", THROWAWAY)
    return AscClient(TokenProvider(cfg), base_url="https://mock",
                     transport=httpx.MockTransport(handler))


def test_version_for_returns_id_and_state():
    def handler(request):
        assert request.url.params.get("filter[versionString]") == "1.0"
        return httpx.Response(200, json={"data": [{"id": "ver1", "attributes": {
            "versionString": "1.0", "appVersionState": "PREPARE_FOR_SUBMISSION"}}]})
    client = _client(handler)

    async def run():
        r = await client.version_for("app1", "IOS", "1.0")
        await client.aclose()
        return r

    assert asyncio.run(run()) == ("ver1", "PREPARE_FOR_SUBMISSION")


def test_version_for_none_when_absent():
    client = _client(lambda request: httpx.Response(200, json={"data": []}))

    async def run():
        r = await client.version_for("app1", "IOS", "9.9")
        await client.aclose()
        return r

    assert asyncio.run(run()) is None


# ---- drop-on-terminal-FAILED backing store ---------------------------------

def test_jobstore_delete_removes_the_row():
    store = JobStore(":memory:")
    store.create("job-1", {"x": 1})
    assert store.get("job-1") is not None
    store.delete("job-1")
    assert store.get("job-1") is None
