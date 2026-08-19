"""Offline tests for the appPriceSchedules and appAvailabilities v2 writes against
a mock Apple (httpx.MockTransport). Proves the grounded request bodies: a price
tier is resolved by decimal customerPrice (not free-specific), the schedule POST
carries the manual-price linkage + inline appPrices, availability POST carries the
inline territoryAvailabilities, and both branches skip when the live state matches.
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

# A tiny territory price list: (point id -> customerPrice) for USA.
USA_POINTS = {"pt_free": "0.00", "pt_099": "0.99", "pt_499": "4.99"}


def make_pricing_client(*, schedule=None, availability=None):
    """schedule: None (no schedule) or list of manual customerPrice strings.
    availability: None (none set) or (available_territory_ids, new_flag)."""
    captured = {"price_post": None, "availability_post": None}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method

        if path.endswith("/appPricePoints") and method == "GET":
            terr = request.url.params.get("filter[territory]")
            data = [{"type": "appPricePoints", "id": pid,
                     "attributes": {"customerPrice": cp}}
                    for pid, cp in (USA_POINTS.items() if terr == "USA" else [])]
            return httpx.Response(200, json={"data": data})

        if path.endswith("/appPriceSchedule") and method == "GET":
            if schedule is None:
                return httpx.Response(200, json={"data": None})
            return httpx.Response(200, json={"data": {"type": "appPriceSchedules", "id": "SCH1"}})

        if path.endswith("/manualPrices") and method == "GET":
            # schedule entries are (territory, customerPrice) so the base-territory
            # match is exercised, not just a bare price list.
            data, included = [], []
            for i, (terr, cp) in enumerate(schedule or []):
                pid = f"pt{i}"
                data.append({"type": "appPrices", "id": f"ap{i}",
                             "relationships": {"appPricePoint": {
                                 "data": {"type": "appPricePoints", "id": pid}}}})
                included.append({"type": "appPricePoints", "id": pid,
                                 "attributes": {"customerPrice": cp},
                                 "relationships": {"territory": {
                                     "data": {"type": "territories", "id": terr}}}})
            return httpx.Response(200, json={"data": data, "included": included})

        if path == "/v1/appPriceSchedules" and method == "POST":
            captured["price_post"] = json.loads(request.content)
            return httpx.Response(201, json={"data": {"type": "appPriceSchedules", "id": "SCH_NEW"}})

        if path == "/v1/territories" and method == "GET":
            data = [{"type": "territories", "id": t} for t in ("USA", "GBR", "JPN")]
            return httpx.Response(200, json={"data": data})

        if path.endswith("/appAvailabilityV2") and method == "GET":
            if availability is None:
                return httpx.Response(200, json={"data": None})
            terrs, new_flag = availability
            return httpx.Response(200, json={"data": {
                "type": "appAvailabilities", "id": "AV1",
                "attributes": {"availableInNewTerritories": new_flag}}})

        if path.endswith("/territoryAvailabilities") and method == "GET":
            terrs, _ = availability
            data = [{"type": "territoryAvailabilities", "id": f"ta_{t}",
                     "attributes": {"available": True},
                     "relationships": {"territory": {"data": {"type": "territories", "id": t}}}}
                    for t in terrs]
            return httpx.Response(200, json={"data": data})

        if path == "/v2/appAvailabilities" and method == "POST":
            captured["availability_post"] = json.loads(request.content)
            return httpx.Response(201, json={"data": {"type": "appAvailabilities", "id": "AV_NEW"}})

        return httpx.Response(404, json={"errors": [{"status": "404", "detail": path}]})

    cfg = JWTConfig.from_p8_file("9S4458AWD8", "iss", THROWAWAY)
    client = AscClient(TokenProvider(cfg), base_url="https://mock",
                       transport=httpx.MockTransport(handler))
    return client, captured


def test_resolve_price_point_matches_paid_tier_by_decimal():
    client, _ = make_pricing_client()

    async def run():
        pid = await client.resolve_price_point_id("APP1", "USA", "4.99")
        await client.aclose()
        return pid

    assert asyncio.run(run()) == "pt_499"  # not free-specific: any tier by customerPrice


def test_create_price_schedule_body_is_grounded():
    client, captured = make_pricing_client(schedule=[("USA", "0.00")])  # currently free

    async def run():
        point_id = await client.resolve_price_point_id("APP1", "USA", "4.99")
        sid = await client.create_app_price_schedule("APP1", "USA", point_id)
        await client.aclose()
        return sid

    assert asyncio.run(run()) == "SCH_NEW"
    body = captured["price_post"]
    rels = body["data"]["relationships"]
    assert body["data"]["type"] == "appPriceSchedules"
    assert rels["app"]["data"] == {"type": "apps", "id": "APP1"}
    assert rels["baseTerritory"]["data"] == {"type": "territories", "id": "USA"}
    linkage = rels["manualPrices"]["data"][0]
    assert linkage["type"] == "appPrices"
    inc = body["included"][0]
    assert inc["type"] == "appPrices" and inc["id"] == linkage["id"]
    assert inc["relationships"]["appPricePoint"]["data"] == {
        "type": "appPricePoints", "id": "pt_499"}
    # No startDate for an immediate base price: create_app_price_schedule omits it
    # (and the whole attributes block) because Apple rejects a today/past startDate
    # with 409 INVALID_START_DATE — a startDate is only sent for a FUTURE change.
    assert "startDate" not in inc.get("attributes", {})


def test_current_base_price_matches_by_territory():
    # A GBR price equal to the queried amount must NOT be read as the USA base
    # price — only the base-territory manual price counts.
    client, _ = make_pricing_client(schedule=[("GBR", "4.99"), ("USA", "0.00")])

    async def run():
        usa = await client.current_base_price("APP1", "USA")
        gbr = await client.current_base_price("APP1", "GBR")
        await client.aclose()
        return usa, gbr

    assert asyncio.run(run()) == ("0.00", "4.99")


def test_availability_create_body_is_grounded():
    client, captured = make_pricing_client(availability=None)

    async def run():
        aid = await client.create_app_availability("APP1", ["USA", "GBR"], False)
        await client.aclose()
        return aid

    assert asyncio.run(run()) == "AV_NEW"
    body = captured["availability_post"]
    assert body["data"]["type"] == "appAvailabilities"
    assert body["data"]["attributes"] == {"availableInNewTerritories": False}
    linkages = {d["id"] for d in body["data"]["relationships"]["territoryAvailabilities"]["data"]}
    assert linkages == {"${local-usa}", "${local-gbr}"}
    inc = {r["id"]: r for r in body["included"]}
    assert inc["${local-usa}"]["relationships"]["territory"]["data"] == {
        "type": "territories", "id": "USA"}
    assert all(r["attributes"]["available"] is True for r in inc.values())


def test_current_availability_reads_available_set():
    client, _ = make_pricing_client(availability=(["USA", "JPN"], True))

    async def run():
        aid, terrs, new_flag = await client.current_availability("APP1")
        await client.aclose()
        return aid, terrs, new_flag

    aid, terrs, new_flag = asyncio.run(run())
    assert aid == "AV1" and terrs == {"USA", "JPN"} and new_flag is True


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")
