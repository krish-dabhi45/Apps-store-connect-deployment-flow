"""Offline tests for the appPriceSchedules and appAvailabilities v2 writes against
a mock Apple (httpx.MockTransport). Proves the grounded request bodies: a price
tier is resolved by decimal customerPrice (not free-specific), the schedule POST
carries the manual-price linkage + inline appPrices, availability POST carries the
inline territoryAvailabilities, and both branches skip when the live state matches.
"""

import asyncio
import json

import httpx


from asc_pipeline.execution.asc_client import AscClient
from asc_pipeline.halt import RetriableError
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
            # Mirrors Apple: the TERRITORY hangs off the appPrice, and the included
            # appPricePoint comes back with attributes only — no relationships block
            # — so a reader that looks for the territory there finds nothing.
            data, included = [], []
            for i, (terr, cp) in enumerate(schedule or []):
                pid = f"pt{i}"
                data.append({"type": "appPrices", "id": f"ap{i}",
                             "relationships": {
                                 "appPricePoint": {"data": {"type": "appPricePoints", "id": pid}},
                                 "territory": {"data": {"type": "territories", "id": terr}}}})
                included.append({"type": "appPricePoints", "id": pid,
                                 "attributes": {"customerPrice": cp}})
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


# ---- subscription prices: reconciled per territory -------------------------
# A subscription price has no baseTerritory to equalize from (unlike the app and
# IAP price SCHEDULES above), so pricing only the base territory left every other
# available territory unpriced and Apple refused the review submission with
# "missing UPFRONT pricing for the following territories: DNK, GTM, NZL, ...".

SUB_EQUALIZED = {"USA": "pt_499", "GBR": "gb_499", "JPN": "jp_600"}      # 4.99 base
SUB_EQUALIZED_9 = {"USA": "pt_999", "GBR": "gb_999", "JPN": "jp_1200"}   # 9.99 base


def make_subscription_client(*, available=("USA", "GBR", "JPN"), priced=("USA",),
                             amount="4.99"):
    """priced: territories that already carry the 4.99-equalized point. `amount` is
    what the plan now asks for — pass "9.99" to exercise a changed price."""
    posted: list[dict] = []
    table = SUB_EQUALIZED if amount == "4.99" else SUB_EQUALIZED_9

    def handler(request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method

        if path == "/v1/subscriptions/SUB1/subscriptionAvailability":
            return httpx.Response(200, json={"data": {"type": "subscriptionAvailabilities",
                                                      "id": "SAV1"}})
        if path == "/v1/subscriptionAvailabilities/SAV1/availableTerritories":
            return httpx.Response(200, json={"data": [
                {"type": "territories", "id": t} for t in available]})
        if path == "/v1/subscriptions/SUB1/prices":
            # Apple returns a relationship WITHOUT `data` unless include names it.
            inc = (request.url.params.get("include") or "").split(",")
            def rels(t):
                out = {}
                if "territory" in inc:
                    out["territory"] = {"data": {"type": "territories", "id": t}}
                if "subscriptionPricePoint" in inc:
                    out["subscriptionPricePoint"] = {"data": {
                        "type": "subscriptionPricePoints", "id": SUB_EQUALIZED[t]}}
                return out
            return httpx.Response(200, json={"data": [
                {"type": "subscriptionPrices", "id": f"pr_{t}", "relationships": rels(t)}
                for t in priced]})
        if path == "/v1/subscriptions/SUB1/pricePoints":
            terr = request.url.params.get("filter[territory]")
            return httpx.Response(200, json={"data": [
                {"type": "subscriptionPricePoints", "id": table[terr],
                 "attributes": {"customerPrice": amount}}] if terr in table else []})
        if path.startswith("/v1/subscriptionPricePoints/") and path.endswith("/equalizations"):
            base = path.split("/")[3]
            src = SUB_EQUALIZED if base == "pt_499" else SUB_EQUALIZED_9
            return httpx.Response(200, json={"data": [
                {"type": "subscriptionPricePoints", "id": pid,
                 "relationships": {"territory": {"data": {"type": "territories", "id": t}}}}
                for t, pid in src.items()]})
        if path == "/v1/subscriptionPrices" and method == "POST":
            posted.append(json.loads(request.content))
            return httpx.Response(201, json={"data": {"type": "subscriptionPrices",
                                                      "id": f"PR{len(posted)}"}})
        return httpx.Response(404, json={"errors": [{"status": "404", "detail": path}]})

    cfg = JWTConfig.from_p8_file("9S4458AWD8", "iss", THROWAWAY)
    client = AscClient(TokenProvider(cfg), base_url="https://mock",
                       transport=httpx.MockTransport(handler))
    return client, posted


def _sync(client, amount="4.99"):
    async def run():
        r = await client.sync_subscription_prices("SUB1", "USA", amount)
        await client.aclose()
        return r
    return asyncio.run(run())


def _points(posted):
    return {b["data"]["relationships"]["subscriptionPricePoint"]["data"]["id"] for b in posted}


def test_subscription_price_is_equalized_into_every_available_territory():
    client, posted = make_subscription_client()          # only USA priced
    assert _sync(client) == (2, 3)
    assert _points(posted) == {"gb_499", "jp_600"}       # USA already correct
    assert all(b["data"]["attributes"]["planType"] == "UPFRONT" for b in posted)
    assert all(b["data"]["relationships"]["subscription"]["data"]
               == {"type": "subscriptions", "id": "SUB1"} for b in posted)


def test_subscription_pricing_writes_nothing_when_already_correct():
    client, posted = make_subscription_client(priced=("USA", "GBR", "JPN"))
    assert _sync(client) == (0, 3)
    assert posted == []


def test_a_changed_price_is_applied_to_every_territory():
    """The gap a per-territory "is it priced at all?" guard leaves open: every
    territory already has A price, so an edited plan amount would never be pushed."""
    client, posted = make_subscription_client(priced=("USA", "GBR", "JPN"), amount="9.99")
    assert _sync(client, "9.99") == (3, 3)
    assert _points(posted) == {"pt_999", "gb_999", "jp_1200"}


def test_pricing_refuses_to_report_success_with_no_available_territories():
    client, posted = make_subscription_client(available=())

    async def run():
        try:
            await client.sync_subscription_prices("SUB1", "USA", "4.99")
            return "no-raise"
        except RetriableError as e:
            return str(e)
        finally:
            await client.aclose()

    assert "no available territories" in asyncio.run(run())
    assert posted == []


def test_unpriced_territories_are_a_named_submit_gap():
    client, _ = make_subscription_client(priced=("USA",))

    async def run():
        gaps = await client.subscription_metadata_gaps("SUB1")
        await client.aclose()
        return gaps

    gaps = asyncio.run(run())
    assert any("2 of its 3 available territories" in g for g in gaps), gaps


if __name__ == "__main__":                                # tests/run_all.py runs files
    for _name, _fn in sorted(list(globals().items())):
        if _name.startswith("test_"):
            _fn()
    print("test_pricing_availability: ok")
