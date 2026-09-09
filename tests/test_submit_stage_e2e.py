"""End-to-end proof that submit_stage actually submits the app.

Drives the whole stage the E2E flow runs (run_pipeline.py --submit/--full ->
submit_stage) against a mock App Store Connect: build preflight, review-detail
check, find/create the review submission, add the version item, poll it into
READY_FOR_REVIEW (fastlane's settle), then PATCH submitted:true. The assertion is
blunt: the submit PATCH fired with submitted=true. If any step silently no-ops,
this fails.
"""

import asyncio
import json
from types import SimpleNamespace

import httpx


from asc_pipeline.execution.asc_client import AscClient
from asc_pipeline.execution.auth.jwt_token import JWTConfig, TokenProvider
from asc_pipeline.orchestrator import submit_stage

from tests.throwaway_key import throwaway_p256_path

THROWAWAY = throwaway_p256_path()
APP_ID, VERSION_ID, VERSION_STRING = "app1", "ver1", "1.0"


async def _noop_sleep(_):
    return None


def _job():
    return SimpleNamespace(payload={
        "app_id": APP_ID, "version_id": VERSION_ID,
        "plan": {"platform": "IOS", "version": {"versionString": VERSION_STRING}},
    })


def make_client(*, build_attached="b1", has_review_detail=True):
    calls = {"item_posts": 0, "submit_patches": 0, "submitted_flag": None,
             "state_reads": 0, "build_patches": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        # ---- build preflight ----
        if path == f"/v1/appStoreVersions/{VERSION_ID}/build" and method == "GET":
            if build_attached:
                return httpx.Response(200, json={"data": {"type": "builds", "id": build_attached}})
            return httpx.Response(404, json={"errors": [{"status": "404"}]})
        if path == f"/v1/appStoreVersions/{VERSION_ID}/relationships/build" and method == "PATCH":
            calls["build_patches"] += 1
            return httpx.Response(204)
        if path == "/v1/builds" and method == "GET":
            return httpx.Response(200, json={"data": [{"type": "builds", "id": "b1",
                "attributes": {"processingState": "VALID"}}]})
        if path.startswith("/v1/builds/"):     # export-compliance read/set on the build
            if method == "PATCH":
                return httpx.Response(200, json={"data": {"id": "b1"}})
            return httpx.Response(200, json={"data": {"id": "b1", "type": "builds",
                "attributes": {"usesNonExemptEncryption": None}}})
        # ---- review-detail preflight ----
        if path == f"/v1/appStoreVersions/{VERSION_ID}/appStoreReviewDetail" and method == "GET":
            if has_review_detail:
                return httpx.Response(200, json={"data": {"type": "appStoreReviewDetails", "id": "rd1"}})
            return httpx.Response(404, json={"errors": [{"status": "404"}]})
        # ---- review submission ----
        if path == f"/v1/apps/{APP_ID}/reviewSubmissions" and method == "GET":
            return httpx.Response(200, json={"data": []})
        if path == "/v1/reviewSubmissions" and method == "POST":
            return httpx.Response(201, json={"data": {"id": "sub1",
                "attributes": {"platform": "IOS", "state": "READY_FOR_REVIEW"}}})
        if path == "/v1/reviewSubmissionItems" and method == "POST":
            calls["item_posts"] += 1
            return httpx.Response(201, json={"data": {"id": "item1"}})
        if path == f"/v1/appStoreVersions/{VERSION_ID}" and method == "GET":
            calls["state_reads"] += 1
            state = "PREPARE_FOR_SUBMISSION" if calls["state_reads"] < 2 else "READY_FOR_REVIEW"
            return httpx.Response(200, json={"data": {"type": "appStoreVersions",
                "id": VERSION_ID, "attributes": {"appVersionState": state}}})
        if path == "/v1/reviewSubmissions/sub1" and method == "PATCH":
            calls["submit_patches"] += 1
            calls["submitted_flag"] = json.loads(request.content)["data"]["attributes"].get("submitted")
            return httpx.Response(200, json={"data": {"id": "sub1"}})
        return httpx.Response(500, json={"errors": [{"detail": f"unexpected {method} {path}"}]})

    cfg = JWTConfig.from_p8_file("9S4458AWD8", "iss", THROWAWAY)
    client = AscClient(TokenProvider(cfg), base_url="https://mock",
                       transport=httpx.MockTransport(handler),
                       sleep=_noop_sleep, review_ready_attempts=5, review_ready_interval=0)
    return client, calls


def test_submit_stage_submits_the_app():
    client, calls = make_client()

    async def run():
        r = await submit_stage(client, _job(), wait=False, interval=0, timeout=0)
        await client.aclose()
        return r

    submission_id, state = asyncio.run(run())
    assert submission_id == "sub1"
    assert calls["item_posts"] == 1            # version added to the submission
    assert calls["state_reads"] >= 2           # polled into READY_FOR_REVIEW first
    assert calls["submit_patches"] == 1        # then submitted
    assert calls["submitted_flag"] is True     # ...with submitted=true — actually submitted


def test_submit_stage_auto_attaches_build_when_unselected():
    # No build selected yet, but a VALID one exists → preflight attaches it, then submits.
    client, calls = make_client(build_attached=None)

    async def run():
        r = await submit_stage(client, _job(), wait=False, interval=0, timeout=0)
        await client.aclose()
        return r

    asyncio.run(run())
    assert calls["build_patches"] == 1         # build selected during preflight
    assert calls["submit_patches"] == 1        # and the app still got submitted
