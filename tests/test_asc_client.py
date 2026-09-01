"""Offline tests for AscClient reconcile against a mock Apple (httpx.MockTransport)."""

import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.execution.asc_client import AscApiError, AscClient, ReconcileError
from asc_pipeline.execution.auth.jwt_token import JWTConfig, TokenProvider

from tests.throwaway_key import throwaway_p256_path

THROWAWAY = throwaway_p256_path()


def make_client(server_state: dict, *, drop_patches: bool = False, rate_limited: bool = False):
    """server_state maps (type,id) -> attributes dict; simulates Apple's live record."""
    seen = {"patches": 0, "auth": None}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("Authorization")
        if rate_limited:
            return httpx.Response(429, json={"errors": [{"status": "429"}]})
        # path: /v1/{type}/{id}
        _, _, rtype, rid = request.url.path.split("/")
        key = (rtype, rid)
        if request.method == "GET":
            return httpx.Response(200, json={"data": {"type": rtype, "id": rid,
                                                      "attributes": server_state.get(key, {})}})
        if request.method == "PATCH":
            seen["patches"] += 1
            attrs = json.loads(request.content)["data"]["attributes"]
            if not drop_patches:
                server_state.setdefault(key, {}).update(attrs)
            return httpx.Response(200, json={"data": {"type": rtype, "id": rid,
                                                      "attributes": server_state.get(key, {})}})
        return httpx.Response(405)

    cfg = JWTConfig.from_p8_file("9S4458AWD8", "iss", THROWAWAY)
    client = AscClient(TokenProvider(cfg), base_url="https://mock",
                       transport=httpx.MockTransport(handler))
    return client, seen


def test_reconcile_skips_when_already_correct():
    state = {("appStoreVersionLocalizations", "L1"): {"name": "Acme Photo", "subtitle": "Fast"}}
    client, seen = make_client(state)

    async def run():
        r = await client.reconcile("appStoreVersionLocalizations", "L1",
                                   {"name": "Acme Photo", "subtitle": "Fast"})
        await client.aclose()
        return r

    assert asyncio.run(run()) == "skipped"
    assert seen["patches"] == 0  # nothing written
    assert seen["auth"].startswith("Bearer ")


def test_reconcile_updates_and_verifies():
    state = {("appStoreVersionLocalizations", "L1"): {"name": "Old Name"}}
    client, seen = make_client(state)

    async def run():
        r = await client.reconcile("appStoreVersionLocalizations", "L1", {"name": "Acme Photo"})
        await client.aclose()
        return r

    assert asyncio.run(run()) == "updated"
    assert seen["patches"] == 1
    assert state[("appStoreVersionLocalizations", "L1")]["name"] == "Acme Photo"


def test_reconcile_readback_mismatch_raises():
    state = {("appStoreVersionLocalizations", "L1"): {"name": "Old Name"}}
    client, _ = make_client(state, drop_patches=True)  # server silently ignores PATCH

    async def run():
        try:
            await client.reconcile("appStoreVersionLocalizations", "L1", {"name": "New"})
            return "no-raise"
        except ReconcileError:
            return "raised"
        finally:
            await client.aclose()

    assert asyncio.run(run()) == "raised"


def test_app_version_state_reads_correct_attribute():
    state = {("appStoreVersions", "V1"): {"appVersionState": "READY_FOR_DISTRIBUTION",
                                          "appStoreState": "READY_FOR_SALE"}}
    client, _ = make_client(state)

    async def run():
        s = await client.app_version_state("V1")
        await client.aclose()
        return s

    assert asyncio.run(run()) == "READY_FOR_DISTRIBUTION"


def test_reconcile_with_supplied_current_makes_one_call():
    """Fix-1: attributes handed in by the caller (from the collection GET) plus the
    PATCH echo replace both of reconcile's reads — 3 round trips become 1."""
    state = {("appStoreVersionLocalizations", "L1"): {"name": "Old Name"}}
    client, _ = make_client(state)
    calls = []
    inner = client._http.request

    async def counting(method, path, **kw):
        calls.append(method)
        return await inner(method, path, **kw)

    client._http.request = counting

    async def run():
        r = await client.reconcile("appStoreVersionLocalizations", "L1",
                                   {"name": "Acme Photo"}, current={"name": "Old Name"})
        await client.aclose()
        return r

    assert asyncio.run(run()) == "updated"
    assert calls == ["PATCH"], f"expected a single PATCH, got {calls}"


def test_reconcile_skips_without_any_call_when_current_matches():
    """An unchanged locale costs zero round trips once `current` is supplied."""
    client, _ = make_client({})
    calls = []
    inner = client._http.request

    async def counting(method, path, **kw):
        calls.append(method)
        return await inner(method, path, **kw)

    client._http.request = counting

    async def run():
        r = await client.reconcile("appStoreVersionLocalizations", "L1",
                                   {"name": "Same"}, current={"name": "Same"})
        await client.aclose()
        return r

    assert asyncio.run(run()) == "skipped"
    assert calls == [], f"expected no HTTP at all, got {calls}"


def _scripted_client(statuses, *, retry_after=None):
    """Replies with each status in turn, then 200. Records the sleeps requested."""
    sent = {"n": 0}
    slept = []

    def handler(request: httpx.Request) -> httpx.Response:
        i = sent["n"]
        sent["n"] += 1
        if i < len(statuses):
            headers = {"Retry-After": retry_after} if retry_after else {}
            return httpx.Response(statuses[i], json={"errors": []}, headers=headers)
        return httpx.Response(200, json={"data": {"id": "A1", "attributes": {"ok": True}}})

    async def fake_sleep(s):
        slept.append(s)

    cfg = JWTConfig.from_p8_file("9S4458AWD8", "iss", THROWAWAY)
    client = AscClient(TokenProvider(cfg), base_url="https://mock",
                       transport=httpx.MockTransport(handler), sleep=fake_sleep)
    return client, sent, slept


def test_rate_limit_is_retried_instead_of_failing_the_phase():
    """Fix-2: a 429 must not surface as an exception — that would burn one of the
    three phase attempts in state_machine.run and eventually mark the job FAILED."""
    client, sent, slept = _scripted_client([429, 429])

    async def run():
        out = await client._request("GET", "/v1/apps")
        await client.aclose()
        return out

    assert asyncio.run(run())["data"]["id"] == "A1"
    assert sent["n"] == 3          # two rate-limited replies, then success
    assert slept == [1.0, 2.0]     # backoff doubles


def test_rate_limit_honours_retry_after_header():
    client, _, slept = _scripted_client([429], retry_after="7")

    async def run():
        await client._request("GET", "/v1/apps")
        await client.aclose()

    asyncio.run(run())
    assert slept == [7.0], f"expected Apple's Retry-After to win, got {slept}"


def test_server_error_is_retried():
    """Fix-4: 500/502/503/504 are Apple-side hiccups; retry rather than strike."""
    client, sent, slept = _scripted_client([500, 503])

    async def run():
        out = await client._request("GET", "/v1/apps")
        await client.aclose()
        return out

    assert asyncio.run(run())["data"]["id"] == "A1"
    assert sent["n"] == 3
    assert slept == [3.0, 3.0]


def test_client_error_still_raises_immediately():
    """A 4xx is our bug — retrying cannot fix it, so it must fail fast."""
    client, sent, _ = _scripted_client([404])

    async def run():
        try:
            await client._request("GET", "/v1/apps")
            return "no-raise"
        except AscApiError as e:
            return e.status
        finally:
            await client.aclose()

    assert asyncio.run(run()) == 404
    assert sent["n"] == 1, "404 must not be retried"


def test_concurrency_is_capped():
    """Fix-3: unbounded fan-out is what manufactures the 429s above."""
    peak = {"now": 0, "max": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"id": "A1", "attributes": {}}})

    cfg = JWTConfig.from_p8_file("9S4458AWD8", "iss", THROWAWAY)
    client = AscClient(TokenProvider(cfg), base_url="https://mock",
                       transport=httpx.MockTransport(handler), max_concurrency=3)
    inner = client._http.request

    async def tracked(method, path, **kw):
        peak["now"] += 1
        peak["max"] = max(peak["max"], peak["now"])
        try:
            await asyncio.sleep(0)  # yield so overlap is observable
            return await inner(method, path, **kw)
        finally:
            peak["now"] -= 1

    client._http.request = tracked

    async def run():
        await asyncio.gather(*(client._request("GET", "/v1/apps") for _ in range(25)))
        await client.aclose()

    asyncio.run(run())
    assert peak["max"] <= 3, f"cap of 3 exceeded: {peak['max']} in flight"


def test_find_subscription_in_app_searches_every_group():
    """A subscription's productId is unique per APP but the filter endpoint is
    group-scoped, so find_subscription_in_app must search EVERY group — a product
    in group G2 is found even when the plan resolves group G1."""
    def handler(request):
        url = str(request.url)
        if url.endswith("/apps/APP/subscriptionGroups"):
            return httpx.Response(200, json={"data": [{"id": "G1"}, {"id": "G2"}]})
        if "subscriptionGroups/G1/subscriptions" in url:
            return httpx.Response(200, json={"data": []})
        if "subscriptionGroups/G2/subscriptions" in url:
            return httpx.Response(200, json={"data": [{"id": "SUB9"}]})
        return httpx.Response(404, json={"errors": [{"detail": "no"}]})

    cfg = JWTConfig.from_p8_file("K", "iss", THROWAWAY)
    client = AscClient(TokenProvider(cfg), base_url="https://mock",
                       transport=httpx.MockTransport(handler))
    got = asyncio.run(client.find_subscription_in_app("APP", "com.app.pro.monthly"))
    asyncio.run(client.aclose())
    assert got == "SUB9"


def test_find_version_by_string_matches_any_state():
    """find_version_by_string returns the version with the exact string in ANY
    state (so the caller can skip a frozen version), or None when absent."""
    versions = {"data": [
        {"id": "v-live", "attributes": {"versionString": "1.0.0", "appStoreState": "READY_FOR_SALE"}},
        {"id": "v-draft", "attributes": {"versionString": "1.1.0", "appStoreState": "PREPARE_FOR_SUBMISSION"}},
    ]}

    def handler(request):
        return httpx.Response(200, json=versions)

    cfg = JWTConfig.from_p8_file("K", "iss", THROWAWAY)
    client = AscClient(TokenProvider(cfg), base_url="https://mock",
                       transport=httpx.MockTransport(handler))
    found = asyncio.run(client.find_version_by_string("APP", "IOS", "1.0.0"))
    missing = asyncio.run(client.find_version_by_string("APP", "IOS", "9.9.9"))
    asyncio.run(client.aclose())
    assert found == ("v-live", {"versionString": "1.0.0", "appStoreState": "READY_FOR_SALE"})
    assert missing is None


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")
