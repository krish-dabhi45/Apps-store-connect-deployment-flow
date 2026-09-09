"""Offline test for create_review_submission's fastlane-style settle poll.

fastlane's submit_for_review adds the version to the review items, then polls the
version into READY_FOR_REVIEW (10 x 15s) before submitting — submitting into the
gap races a 409. This verifies we poll appVersionState until READY_FOR_REVIEW and
only then PATCH submitted:true.
"""

import asyncio
import json

import httpx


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


def _client_capturing_items(*, ready_after=1):
    """Mock the fresh-submission path, capturing every reviewSubmissionItem POST
    body so a test can assert WHICH resources were added (version + product versions)."""
    seen = {"items": []}

    def handler(request):
        path, method = request.url.path, request.method
        if path == f"/v1/apps/{APP_ID}/reviewSubmissions" and method == "GET":
            return httpx.Response(200, json={"data": []})
        if path == "/v1/reviewSubmissions" and method == "POST":
            return httpx.Response(201, json={"data": {"id": "sub1",
                "attributes": {"platform": "IOS", "state": "READY_FOR_REVIEW"}}})
        if path == "/v1/reviewSubmissionItems" and method == "POST":
            rels = json.loads(request.content)["data"]["relationships"]
            rel = next(k for k in rels if k != "reviewSubmission")
            seen["items"].append((rel, rels[rel]["data"]["id"]))
            return httpx.Response(201, json={"data": {"id": f"item{len(seen['items'])}"}})
        if path == f"/v1/appStoreVersions/{VERSION_ID}" and method == "GET":
            return httpx.Response(200, json={"data": {"type": "appStoreVersions",
                "id": VERSION_ID, "attributes": {"appVersionState": "READY_FOR_REVIEW"}}})
        if path == "/v1/reviewSubmissions/sub1" and method == "PATCH":
            return httpx.Response(200, json={"data": {"id": "sub1"}})
        return httpx.Response(500, json={"errors": [{"detail": f"unexpected {method} {path}"}]})

    cfg = JWTConfig.from_p8_file("9S4458AWD8", "iss", THROWAWAY)
    client = AscClient(TokenProvider(cfg), base_url="https://mock",
                       transport=httpx.MockTransport(handler),
                       sleep=_noop_sleep, review_ready_attempts=10, review_ready_interval=0)
    return client, seen


def test_subscription_versions_are_submitted_with_the_app_version():
    """The fix for the MISSING_METADATA deadlock: a first auto-renewable
    subscription must be submitted WITH the app version. Its subscriptionVersion is
    added as its own review item, in the same submission as the appStoreVersion."""
    client, seen = _client_capturing_items()

    async def run():
        return await client.create_review_submission(
            APP_ID, "IOS", VERSION_ID,
            product_versions=[("subscriptionVersion", "subscriptionVersions", "sv-monthly"),
                              ("subscriptionVersion", "subscriptionVersions", "sv-yearly")])

    sid = asyncio.run(run())
    asyncio.run(client.aclose())
    assert sid == "sub1"
    assert ("appStoreVersion", VERSION_ID) in seen["items"]
    assert ("subscriptionVersion", "sv-monthly") in seen["items"]
    assert ("subscriptionVersion", "sv-yearly") in seen["items"]
    assert len(seen["items"]) == 3


def _resume_client(*, honour_include=True):
    """Mock Apple for the RESUME path: an open submission that already holds the
    app version item. Mirrors Apple's real behaviour — the items listing carries a
    relationships block ONLY when `include` asks for it."""
    seen = {"item_posts": [], "include": None, "submitted": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if path == f"/v1/apps/{APP_ID}/reviewSubmissions" and method == "GET":
            return httpx.Response(200, json={"data": [{"id": "sub1", "attributes": {
                "platform": "IOS", "state": "READY_FOR_REVIEW"}}]})
        if path == "/v1/reviewSubmissions/sub1/items" and method == "GET":
            seen["include"] = request.url.params.get("include")
            item = {"type": "reviewSubmissionItems", "id": "i1",
                    "attributes": {"state": "READY_FOR_REVIEW"}}
            if honour_include and seen["include"]:
                item["relationships"] = {
                    "appStoreVersion": {"data": {"type": "appStoreVersions", "id": VERSION_ID}},
                    "subscriptionVersion": {"data": None},
                    "inAppPurchaseVersion": {"data": None}}
            return httpx.Response(200, json={"data": [item]})
        if path == "/v1/reviewSubmissionItems" and method == "POST":
            rels = json.loads(request.content)["data"]["relationships"]
            rel = next(r for r in ("appStoreVersion", "subscriptionVersion") if r in rels)
            rid = rels[rel]["data"]["id"]
            if (rel, rid) in seen["item_posts"] or (rel == "appStoreVersion"):
                # Apple's real reply to re-adding what is already there.
                return httpx.Response(409, json={"errors": [{"detail":
                    f"appStoreVersion with id {rid} was already added to this reviewSubmission."}]})
            seen["item_posts"].append((rel, rid))
            return httpx.Response(201, json={"data": {"id": f"item{len(seen['item_posts'])}"}})
        if path == f"/v1/appStoreVersions/{VERSION_ID}" and method == "GET":
            return httpx.Response(200, json={"data": {"type": "appStoreVersions", "id": VERSION_ID,
                "attributes": {"appVersionState": "READY_FOR_REVIEW"}}})
        if path == "/v1/reviewSubmissions/sub1" and method == "PATCH":
            seen["submitted"] = True
            return httpx.Response(200, json={"data": {"id": "sub1"}})
        return httpx.Response(500, json={"errors": [{"detail": f"unexpected {method} {path}"}]})

    cfg = JWTConfig.from_p8_file("9S4458AWD8", "iss", THROWAWAY)
    client = AscClient(TokenProvider(cfg), base_url="https://mock",
                       transport=httpx.MockTransport(handler),
                       sleep=_noop_sleep, review_ready_attempts=2, review_ready_interval=0)
    return client, seen


def test_resume_does_not_re_add_an_item_apple_already_holds():
    """A submit that failed halfway leaves the app version attached to the open
    draft. Resuming must recognise that and add only what is missing — reading the
    items without `include` made every item look unattached and re-POSTed the
    version, which Apple 409s, so the deploy could never be resumed."""
    client, seen = _resume_client()

    async def run():
        sid = await client.create_review_submission(
            APP_ID, "IOS", VERSION_ID,
            product_versions=[("subscriptionVersion", "subscriptionVersions", "sv-monthly")])
        await client.aclose()
        return sid

    assert asyncio.run(run()) == "sub1"
    assert seen["include"] == ("appStoreVersion,subscriptionVersion,"
                               "inAppPurchaseVersion,subscriptionGroupVersion")
    assert seen["item_posts"] == [("subscriptionVersion", "sv-monthly")]  # version not re-added
    assert seen["submitted"] is True


def test_a_resource_parked_in_a_stray_submission_is_released_not_reported():
    """Adding a subscriptionVersion makes Apple park the subscription GROUP version
    in a platform-less draft of its own. It then refuses our submit because the
    group version is not in ours, and refuses to add it because it is in another —
    a deadlock only removing the stray item breaks. A submission Apple already has
    (submittedDate set) must be left alone."""
    GROUP_V = "gv1"
    seen = {"deleted": [], "item_posts": [], "submitted": False}

    def items_of(sid):
        if sid == "sub1":
            return [{"type": "reviewSubmissionItems", "id": "i-ver", "relationships": {
                "appStoreVersion": {"data": {"type": "appStoreVersions", "id": VERSION_ID}}}}]
        if sid == "stray":
            return [{"type": "reviewSubmissionItems", "id": "i-gv", "relationships": {
                "subscriptionGroupVersion": {
                    "data": {"type": "subscriptionGroupVersions", "id": GROUP_V}}}}]
        return [{"type": "reviewSubmissionItems", "id": "i-inflight", "relationships": {
            "subscriptionGroupVersion": {
                "data": {"type": "subscriptionGroupVersions", "id": GROUP_V}}}}]

    def handler(request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if path == f"/v1/apps/{APP_ID}/reviewSubmissions" and method == "GET":
            return httpx.Response(200, json={"data": [
                {"id": "sub1", "attributes": {"platform": "IOS", "state": "READY_FOR_REVIEW",
                                              "submittedDate": None}},
                {"id": "stray", "attributes": {"platform": None, "state": "READY_FOR_REVIEW",
                                               "submittedDate": None}},
                {"id": "inflight", "attributes": {"platform": "IOS", "state": "IN_REVIEW",
                                                  "submittedDate": "2026-08-19T10:26:24Z"}}]})
        if path.endswith("/items") and method == "GET":
            return httpx.Response(200, json={"data": items_of(path.split("/")[3])})
        if path.startswith("/v1/reviewSubmissionItems/") and method == "DELETE":
            seen["deleted"].append(path.rsplit("/", 1)[1])
            return httpx.Response(204)
        if path == "/v1/reviewSubmissionItems" and method == "POST":
            rels = json.loads(request.content)["data"]["relationships"]
            seen["item_posts"] += [k for k in rels if k != "reviewSubmission"]
            return httpx.Response(201, json={"data": {"id": "item1"}})
        if path == f"/v1/appStoreVersions/{VERSION_ID}" and method == "GET":
            return httpx.Response(200, json={"data": {"type": "appStoreVersions", "id": VERSION_ID,
                "attributes": {"appVersionState": "READY_FOR_REVIEW"}}})
        if path == "/v1/reviewSubmissions/sub1" and method == "PATCH":
            seen["submitted"] = True
            return httpx.Response(200, json={"data": {"id": "sub1"}})
        return httpx.Response(500, json={"errors": [{"detail": f"unexpected {method} {path}"}]})

    cfg = JWTConfig.from_p8_file("9S4458AWD8", "iss", THROWAWAY)
    client = AscClient(TokenProvider(cfg), base_url="https://mock",
                       transport=httpx.MockTransport(handler),
                       sleep=_noop_sleep, review_ready_attempts=2, review_ready_interval=0)

    async def run():
        sid = await client.create_review_submission(
            APP_ID, "IOS", VERSION_ID,
            product_versions=[("subscriptionGroupVersion", "subscriptionGroupVersions", GROUP_V)])
        await client.aclose()
        return sid

    assert asyncio.run(run()) == "sub1"
    assert seen["deleted"] == ["i-gv"], "only the stray draft's item may be removed"
    assert seen["item_posts"] == ["subscriptionGroupVersion"]   # version already attached
    assert seen["submitted"] is True
