"""Offline tests for the submit-stage preflight and build selection.

The reviewSubmissionItems POST 409s ("the build ... was not found",
"the appStoreReviewDetail ... was not found") when a version reaches submission
without a build attached or without a review detail. These exercise the preflight
that turns that opaque 409 into an automatic build attach (fastlane's
select_build), a processing wait (fastlane's wait_for_build_processing), or a
precise halt naming the exact blocker.
"""

import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.execution.asc_client import AscClient
from asc_pipeline.execution.auth.jwt_token import JWTConfig, TokenProvider
from asc_pipeline.execution.poller import wait_for_build_valid
from asc_pipeline.halt import PipelineHalt
from asc_pipeline.orchestrator import _submit_preflight

from tests.throwaway_key import throwaway_p256_path

THROWAWAY = throwaway_p256_path()

APP_ID, VERSION_ID, VERSION_STRING = "app1", "ver1", "1.2.0"


def make_client(*, attached_build=None, builds=(), has_review_detail=False,
                flip_to_valid_after=None):
    """A mock Apple exposing just the endpoints the preflight touches.

    attached_build: build id already linked to the version (None = none linked;
    Apple 404s the relationship read in that case). builds: list of
    {"id","state"} newest-first that /v1/builds returns, filtered by
    processingState when the query asks for VALID. flip_to_valid_after: if set,
    the Nth unfiltered /v1/builds read flips builds[0] to VALID (simulates a
    build finishing processing mid-wait).
    """
    seen = {"attached": attached_build, "patches": [], "newest_reads": 0}
    state = {"builds": [dict(b) for b in builds]}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/v1/appStoreVersions/{VERSION_ID}/build":
            if seen["attached"] is None:
                return httpx.Response(404, json={"errors": [{"status": "404"}]})
            return httpx.Response(200, json={"data": {"type": "builds", "id": seen["attached"]}})
        if path == f"/v1/appStoreVersions/{VERSION_ID}/relationships/build":
            bid = json.loads(request.content)["data"]["id"]
            seen["patches"].append(bid)
            seen["attached"] = bid
            return httpx.Response(204)
        if path == "/v1/builds":
            want_valid = request.url.params.get("filter[processingState]") == "VALID"
            if not want_valid:
                seen["newest_reads"] += 1
                if flip_to_valid_after and seen["newest_reads"] >= flip_to_valid_after \
                        and state["builds"]:
                    state["builds"][0]["state"] = "VALID"
            pool = [b for b in state["builds"] if not want_valid or b["state"] == "VALID"]
            data = [{"type": "builds", "id": b["id"],
                     "attributes": {"processingState": b["state"]}} for b in pool]
            return httpx.Response(200, json={"data": data})
        if path == f"/v1/appStoreVersions/{VERSION_ID}/appStoreReviewDetail":
            if not has_review_detail:
                return httpx.Response(404, json={"errors": [{"status": "404"}]})
            return httpx.Response(200, json={"data": {"type": "appStoreReviewDetails", "id": "rd1"}})
        return httpx.Response(500, json={"errors": [{"detail": f"unexpected {path}"}]})

    cfg = JWTConfig.from_p8_file("9S4458AWD8", "iss", THROWAWAY)
    client = AscClient(TokenProvider(cfg), base_url="https://mock",
                       transport=httpx.MockTransport(handler))
    return client, seen


def _plan():
    return {"platform": "IOS", "version": {"versionString": VERSION_STRING}}


async def _run_preflight(client, *, wait=False, interval=0.001, timeout=0.05):
    try:
        await _submit_preflight(client, APP_ID, VERSION_ID, _plan(),
                                wait=wait, interval=interval, timeout=timeout)
        return None
    except PipelineHalt as e:
        return e
    finally:
        await client.aclose()


# ---- build selection (client) ----------------------------------------------

def test_ensure_build_selected_attaches_latest_valid_build():
    client, seen = make_client(attached_build=None,
                               builds=[{"id": "b99", "state": "VALID"},
                                       {"id": "b98", "state": "VALID"}])

    async def run():
        r = await client.ensure_build_selected(APP_ID, VERSION_ID, VERSION_STRING)
        await client.aclose()
        return r

    assert asyncio.run(run()) == "b99"       # newest VALID build
    assert seen["patches"] == ["b99"]         # attached exactly once


def test_ensure_build_selected_noop_when_already_attached():
    client, seen = make_client(attached_build="b10",
                               builds=[{"id": "b99", "state": "VALID"}])

    async def run():
        r = await client.ensure_build_selected(APP_ID, VERSION_ID, VERSION_STRING)
        await client.aclose()
        return r

    assert asyncio.run(run()) == "b10"        # keeps the existing selection
    assert seen["patches"] == []              # no re-attach


def test_ensure_build_selected_none_when_only_processing():
    client, seen = make_client(attached_build=None,
                               builds=[{"id": "b99", "state": "PROCESSING"}])

    async def run():
        r = await client.ensure_build_selected(APP_ID, VERSION_ID, VERSION_STRING)
        await client.aclose()
        return r

    assert asyncio.run(run()) is None         # not VALID yet → nothing attached
    assert seen["patches"] == []


def test_wait_for_build_valid_returns_last_state_on_timeout():
    client, _ = make_client(builds=[{"id": "b99", "state": "PROCESSING"}])
    ticks = iter([0.0, 0.0, 1.0, 2.0])  # third read is past the 0.5s timeout

    async def run():
        b = await wait_for_build_valid(client, APP_ID, VERSION_STRING, 0.001, 0.5,
                                       clock=lambda: next(ticks), sleep=_noop_sleep)
        await client.aclose()
        return b

    assert asyncio.run(run()) == {"id": "b99", "state": "PROCESSING"}


async def _noop_sleep(_):
    return None


# ---- preflight (orchestrator) ----------------------------------------------

def test_preflight_passes_when_build_and_review_detail_present():
    client, _ = make_client(attached_build="b10", has_review_detail=True)
    assert asyncio.run(_run_preflight(client)) is None


def test_preflight_auto_attaches_valid_build_then_passes():
    client, seen = make_client(attached_build=None,
                               builds=[{"id": "b99", "state": "VALID"}],
                               has_review_detail=True)
    assert asyncio.run(_run_preflight(client)) is None
    assert seen["patches"] == ["b99"]         # build auto-selected


def test_preflight_halts_precisely_when_build_still_processing():
    client, _ = make_client(attached_build=None,
                            builds=[{"id": "b99", "state": "PROCESSING"}],
                            has_review_detail=True)
    halt = asyncio.run(_run_preflight(client, wait=False))
    assert isinstance(halt, PipelineHalt) and halt.stage == "submit"
    assert len(halt.reasons) == 1 and "PROCESSING" in halt.reasons[0]


def test_preflight_halts_when_no_build_uploaded():
    client, _ = make_client(attached_build=None, builds=[], has_review_detail=True)
    halt = asyncio.run(_run_preflight(client))
    assert "no build uploaded" in halt.reasons[0]


def test_preflight_waits_through_processing_then_attaches():
    # PROCESSING on the first newest read, VALID on the second → wait attaches it.
    client, seen = make_client(attached_build=None,
                               builds=[{"id": "b99", "state": "PROCESSING"}],
                               has_review_detail=True, flip_to_valid_after=2)
    assert asyncio.run(_run_preflight(client, wait=True, interval=0.001, timeout=1.0)) is None
    assert seen["patches"] == ["b99"]


def test_preflight_halts_with_both_reasons_when_all_missing():
    client, _ = make_client(attached_build=None, builds=[], has_review_detail=False)
    halt = asyncio.run(_run_preflight(client))
    assert len(halt.reasons) == 2
    assert any("build" in r for r in halt.reasons)
    assert any("appStoreReviewDetail" in r for r in halt.reasons)


# ---- precise review-detail diagnostics -------------------------------------

def test_review_details_blockers_names_the_missing_phone():
    client, _ = make_client()  # no requests made; review_details_blockers is pure
    # The real-world case: first/last/email present, phone omitted.
    attrs = {"contactFirstName": "Krish", "contactLastName": "Dabhi",
             "contactEmail": "k@example.com", "demoAccountRequired": False}
    blockers = client.review_details_blockers(attrs)
    assert blockers == ["review.contact_phone is missing"]
    assert not client.review_details_creatable(attrs)


def test_review_details_blockers_flags_phone_without_plus():
    client, _ = make_client()
    attrs = {"contactFirstName": "K", "contactLastName": "D",
             "contactEmail": "k@example.com", "contactPhone": "9198…",
             "demoAccountRequired": False}
    blockers = client.review_details_blockers(attrs)
    assert len(blockers) == 1 and "must start with '+'" in blockers[0]


def test_review_details_creatable_when_complete():
    client, _ = make_client()
    attrs = {"contactFirstName": "K", "contactLastName": "D",
             "contactEmail": "k@example.com", "contactPhone": "+919811111111",
             "demoAccountRequired": False}
    assert client.review_details_blockers(attrs) == []
    assert client.review_details_creatable(attrs)


def test_preflight_names_the_exact_missing_field():
    # Build fine, review detail absent on ASC, and the plan shows only the phone
    # is missing → the halt must name review.contact_phone specifically.
    client, _ = make_client(attached_build="b1", has_review_detail=False)
    plan = {"platform": "IOS", "version": {"versionString": VERSION_STRING},
            "review_details": {"contactFirstName": "Krish", "contactLastName": "Dabhi",
                               "contactEmail": "k@example.com", "demoAccountRequired": False}}

    async def run():
        try:
            await _submit_preflight(client, APP_ID, VERSION_ID, plan,
                                    wait=False, interval=0, timeout=0)
            return None
        except PipelineHalt as e:
            return e
        finally:
            await client.aclose()

    halt = asyncio.run(run())
    assert isinstance(halt, PipelineHalt)
    assert len(halt.reasons) == 1
    assert "review.contact_phone is missing" in halt.reasons[0]
    assert "review.contact_first_name" not in halt.reasons[0]  # not a laundry list


def _plan_with_subs(*product_ids):
    return {"version": {"versionString": "1.4.0"},
            "products": {"subscription_group": "Stride Pro",
                         "subscriptions": [{"product_id": p} for p in product_ids]},
            "review_details": {}}


class _SubsClient:
    """Every subscription exists and every one is MISSING_METADATA."""

    def __init__(self, state="MISSING_METADATA"):
        self.state = state

    async def find_subscription_group(self, app_id, name):
        return "G1"

    async def find_subscription(self, group_id, product_id):
        return f"S-{product_id}"

    async def subscription_state(self, sub_id):
        return self.state


def test_subscriptions_missing_the_same_thing_are_one_blocker_not_one_each():
    """A live halt printed the same 40-word fix twice, once per subscription, run
    together with an unrelated build blocker into a single 90-word line. Three
    subscriptions missing the same two fields is ONE thing to fix."""
    from asc_pipeline.orchestrator import _subscription_blockers

    reasons = asyncio.run(_subscription_blockers(
        _SubsClient(), "APP1", _plan_with_subs("bz.stride.pro.weekly", "bz.stride.pro.yearly")))
    assert len(reasons) == 1, reasons
    assert "2 subscriptions are" in reasons[0]
    assert "bz.stride.pro.weekly, bz.stride.pro.yearly" in reasons[0]
    assert reasons[0].count("review_screenshot") == 1, "the fix is stated once, not per product"

    one = asyncio.run(_subscription_blockers(
        _SubsClient(), "APP1", _plan_with_subs("bz.stride.pro.weekly")))
    assert "1 subscription is" in one[0], one          # the sentence reads either way


def test_a_halt_renders_one_line_per_blocker():
    """`str(halt)` used to join every reason with "; ", which is what turned a
    missing binary and two incomplete subscriptions into one unreadable line."""
    from asc_pipeline.halt import PipelineHalt

    single = PipelineHalt("submit", ["no build uploaded for version 1.4.0"])
    assert str(single) == "halt at submit: no build uploaded for version 1.4.0"

    many = PipelineHalt("submit", ["no build uploaded", "2 subscriptions are MISSING_METADATA"])
    lines = str(many).splitlines()
    assert lines[0] == "halt at submit — 2 blockers, fix them in this order:"
    assert lines[1].strip() == "1. no build uploaded"
    assert lines[2].strip() == "2. 2 subscriptions are MISSING_METADATA"

    # A caller that reports the same cause twice cannot produce a wall of text.
    assert PipelineHalt("submit", ["same", "same"]).reasons == ["same"]
