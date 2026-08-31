"""Get-or-create for products (IAP / subscription) must be robust across EVERY
'product id already used' scenario, not one error string:

  1. exists in this app          -> reuse, no create
  2. not there                   -> create
  3. concurrent create (race)    -> create 409s, re-find locates it -> reuse
  4. taken in another app/deleted-> create 409s AND re-find misses -> HaltForHuman
  5. non-409 create error        -> propagates as the retriable AscApiError

Driven through the real _find_or_create used by push_api's one_iap / one_sub.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from asc_pipeline.execution.asc_client import AscApiError, AscClient
from asc_pipeline.execution.auth.jwt_token import JWTConfig, TokenProvider
from asc_pipeline.execution.push_api import _find_or_create
from asc_pipeline.halt import HaltForHuman
from tests.throwaway_key import throwaway_p256_path


def _run(coro):
    return asyncio.run(coro)


def test_find_subscription_in_app_searches_every_group():
    """A subscription created in group G2 must be found even when the plan
    resolves group G1 — the group-scoped filter would miss it and the create
    would 409."""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/apps/APP/subscriptionGroups"):
            return httpx.Response(200, json={"data": [{"id": "G1"}, {"id": "G2"}]})
        if "subscriptionGroups/G1/subscriptions" in url:
            return httpx.Response(200, json={"data": []})          # not here
        if "subscriptionGroups/G2/subscriptions" in url:
            return httpx.Response(200, json={"data": [{"id": "SUB9"}]})  # lives here
        return httpx.Response(404, json={"errors": [{"detail": "no"}]})

    cfg = JWTConfig.from_p8_file("K", "iss", throwaway_p256_path())
    client = AscClient(TokenProvider(cfg), base_url="https://mock",
                       transport=httpx.MockTransport(handler))
    got = _run(client.find_subscription_in_app("APP", "com.app.pro.monthly"))
    _run(client.aclose())
    assert got == "SUB9"


def _409():
    return AscApiError(409, '{"errors":[{"detail":"This product ID has already been used"}]}')


def test_1_existing_product_is_reused_without_create():
    created = []

    async def find():
        return "existing-id"

    async def create():
        created.append(1)
        return "new-id"

    assert _run(_find_or_create(product_id="p", find=find, create=create)) == "existing-id"
    assert created == []            # never attempted a create


def test_2_absent_product_is_created():
    async def find():
        return None

    async def create():
        return "new-id"

    assert _run(_find_or_create(product_id="p", find=find, create=create)) == "new-id"


def test_3_race_create_409_then_refind_reuses():
    # find: miss first, hit on the post-409 retry (another run created it).
    calls = {"find": 0}

    async def find():
        calls["find"] += 1
        return None if calls["find"] == 1 else "raced-id"

    async def create():
        raise _409()

    assert _run(_find_or_create(product_id="p", find=find, create=create)) == "raced-id"
    assert calls["find"] == 2


def test_4_taken_elsewhere_halts_for_human():
    # find always misses (product lives in another app / was deleted).
    async def find():
        return None

    async def create():
        raise _409()

    with pytest.raises(HaltForHuman) as ei:
        _run(_find_or_create(product_id="app.arruler.pro.monthly", find=find, create=create))
    msg = str(ei.value)
    assert "app.arruler.pro.monthly" in msg and "not resume" in msg


def test_5_non_409_create_error_propagates():
    async def find():
        return None

    async def create():
        raise AscApiError(500, "server error")

    with pytest.raises(AscApiError):        # NOT converted to a halt
        _run(_find_or_create(product_id="p", find=find, create=create))


if __name__ == "__main__":
    for k, v in dict(globals()).items():
        if k.startswith("test_"):
            v()
    print("OK")
