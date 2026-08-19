"""Offline test for create_review_submission's fastlane-style settle poll.

fastlane's submit_for_review adds the version to the review items, then polls the
version into READY_FOR_REVIEW (10 x 15s) before submitting — submitting into the
gap races a 409. This verifies we poll appVersionState until READY_FOR_REVIEW and
only then PATCH submitted:true.
"""

import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.execution.asc_client import AscClient
from asc_pipeline.execution.auth.jwt_token import JWTConfig, TokenProvider

from tests.throwaway_key import throwaway_p256_path

THROWAWAY = throwaway_p256_path()
APP_ID, VERSION_ID = "app1", "ver1"


async def _noop_sleep(_):
    return None


def make_client(*, ready_after: int):
    """Mock Apple for the fresh-submission path. appVersionState returns
    PREPARE_FOR_SUBMISSION until the `ready_after`-th read, then READY_FOR_REVIEW.
    """
    seen = {"item_posts": 0, "submit_patches": 0, "state_reads": 0, "submitted_state": None}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        if path == f"/v1/apps/{APP_ID}/reviewSubmissions" and method == "GET":
            return httpx.Response(200, json={"data": []})              # no open submission
        if path == "/v1/reviewSubmissions" and method == "POST":
            return httpx.Response(201, json={"data": {"id": "sub1",
                "attributes": {"platform": "IOS", "state": "READY_FOR_REVIEW"}}})
        if path == "/v1/reviewSubmissionItems" and method == "POST":
            seen["item_posts"] += 1
            return httpx.Response(201, json={"data": {"id": "item1"}})
        if path == f"/v1/appStoreVersions/{VERSION_ID}" and method == "GET":
            seen["state_reads"] += 1
            state = "READY_FOR_REVIEW" if seen["state_reads"] >= ready_after else "PREPARE_FOR_SUBMISSION"
            return httpx.Response(200, json={"data": {"type": "appStoreVersions",
                "id": VERSION_ID, "attributes": {"appVersionState": state}}})
        if path == "/v1/reviewSubmissions/sub1" and method == "PATCH":
            seen["submit_patches"] += 1
            seen["submitted_state"] = seen["state_reads"]  # reads done before submit
            attrs = json.loads(request.content)["data"]["attributes"]
            seen["submitted_flag"] = attrs.get("submitted")
            return httpx.Response(200, json={"data": {"id": "sub1"}})
        return httpx.Response(500, json={"errors": [{"detail": f"unexpected {method} {path}"}]})

    cfg = JWTConfig.from_p8_file("9S4458AWD8", "iss", THROWAWAY)
    client = AscClient(TokenProvider(cfg), base_url="https://mock",
                       transport=httpx.MockTransport(handler),
                       sleep=_noop_sleep, review_ready_attempts=10, review_ready_interval=0)
    return client, seen


def test_submits_only_after_version_reaches_ready_for_review():
    client, seen = make_client(ready_after=3)   # ready on the 3rd state read

    async def run():
        sid = await client.create_review_submission(APP_ID, "IOS", VERSION_ID)
        await client.aclose()
        return sid

    assert asyncio.run(run()) == "sub1"
    assert seen["item_posts"] == 1
    assert seen["submit_patches"] == 1
    assert seen["submitted_flag"] is True
    assert seen["state_reads"] == 3             # polled until READY_FOR_REVIEW
    assert seen["submitted_state"] == 3         # submit happened after the poll, not before


def test_submit_proceeds_after_poll_exhaustion():
    # Version never reaches READY_FOR_REVIEW: we still submit (letting Apple's real
    # error surface) rather than silently blocking. attempts capped low here.
    client, seen = make_client(ready_after=999)
    client._review_ready_attempts = 4

    async def run():
        await client.create_review_submission(APP_ID, "IOS", VERSION_ID)
        await client.aclose()

    asyncio.run(run())
    assert seen["state_reads"] == 4             # exhausted the attempts
    assert seen["submit_patches"] == 1          # still attempted the submit
