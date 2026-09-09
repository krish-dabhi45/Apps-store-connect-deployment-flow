"""Read-only dump of a subscription's live App Store Connect state, so we can see
exactly what Apple is holding MISSING_METADATA for instead of inferring it.

Usage:  python diagnose_subscription.py bz.quill.pro.monthly bz.quill.pro.yearly

Makes only GET requests, against your own account, using the same .env the
pipeline uses. Prints the raw Apple JSON for every metadata piece a subscription
needs. Paste the output back."""
import asyncio
import json
import sys

from asc_pipeline.config import load_config
from asc_pipeline.orchestrator import build_asc_client


async def dump(client, app_id: str, product_id: str) -> None:
    print(f"\n{'='*70}\n{product_id}\n{'='*70}")
    sub_id = await client.find_subscription_in_app(app_id, product_id)
    if not sub_id:
        print("  NOT FOUND in App Store Connect")
        return

    async def get(path, **params):
        try:
            return await client._request("GET", path, params=params or None)
        except Exception as e:  # noqa: BLE001 — diagnostic, show whatever Apple says
            return {"_error": str(e)}

    sub = await get(f"/v1/subscriptions/{sub_id}")
    attrs = sub.get("data", {}).get("attributes", {})
    print(f"  state           : {attrs.get('state')}")
    print(f"  name (ref)      : {attrs.get('name')!r}")
    print(f"  productId       : {attrs.get('productId')!r}")
    print(f"  subscriptionPeriod: {attrs.get('subscriptionPeriod')!r}")
    print(f"  groupLevel      : {attrs.get('groupLevel')!r}")
    print(f"  familySharable  : {attrs.get('familySharable')!r}")

    locs = await get(f"/v1/subscriptions/{sub_id}/subscriptionLocalizations")
    print("  localizations:")
    for loc in locs.get("data", []) or []:
        a = loc.get("attributes", {})
        print(f"    - locale={a.get('locale')!r} name={a.get('name')!r} "
              f"state={a.get('state')!r} description={(a.get('description') or '')[:40]!r}")

    avail = await get(f"/v1/subscriptions/{sub_id}/subscriptionAvailability",
                      **{"include": "availableTerritories", "limit[availableTerritories]": "5"})
    ad = avail.get("data")
    if ad:
        print(f"  availability    : availableInNewTerritories="
              f"{ad.get('attributes', {}).get('availableInNewTerritories')} "
              f"(+ territory list)")
    else:
        print(f"  availability    : {avail!r}")

    prices = await get(f"/v1/subscriptions/{sub_id}/prices",
                       **{"include": "subscriptionPricePoint,territory", "limit": "200"})
    rows = prices.get("data", []) or []
    print(f"  prices ({len(rows)}):")
    inc = {(i["type"], i["id"]): i for i in prices.get("included", []) or []}
    for p in rows:
        rel = p.get("relationships", {})
        pp = rel.get("subscriptionPricePoint", {}).get("data") or {}
        terr = rel.get("territory", {}).get("data") or {}
        ppa = inc.get(("subscriptionPricePoints", pp.get("id")), {}).get("attributes", {})
        print(f"    - planType={p.get('attributes', {}).get('planType')!r} "
              f"territory={terr.get('id')!r} customerPrice={ppa.get('customerPrice')!r} "
              f"startDate={p.get('attributes', {}).get('startDate')!r} "
              f"preserved={p.get('attributes', {}).get('preserved')!r}")

    shot = await get(f"/v1/subscriptions/{sub_id}/appStoreReviewScreenshot")
    sd = shot.get("data")
    if sd:
        a = sd.get("attributes", {})
        print(f"  review screenshot: fileName={a.get('fileName')!r} "
              f"assetDeliveryState={json.dumps(a.get('assetDeliveryState'))}")
    else:
        print(f"  review screenshot: {shot!r}")

    vers = await get(f"/v1/subscriptions/{sub_id}/versions")
    print("  subscriptionVersions (submission state):")
    for v in vers.get("data", []) or []:
        a = v.get("attributes", {})
        print(f"    - id={v.get('id')} version={a.get('version')} state={a.get('state')!r}")

    grp = await get(f"/v1/subscriptions/{sub_id}/group")
    gid = grp.get("data", {}).get("id")
    print(f"  group id        : {gid}")
    if gid:
        gl = await get(f"/v1/subscriptionGroups/{gid}/subscriptionGroupLocalizations")
        for loc in gl.get("data", []) or []:
            a = loc.get("attributes", {})
            print(f"    group loc: locale={a.get('locale')!r} name={a.get('name')!r} "
                  f"state={a.get('state')!r}")


async def main() -> None:
    product_ids = sys.argv[1:] or ["bz.quill.pro.monthly", "bz.quill.pro.yearly"]
    cfg = load_config()
    client = build_asc_client(cfg)
    try:
        items, _ = await client._get_all("/v1/apps", params={"filter[bundleId]": "bz.quill.app"})
        app_id = items[0]["id"]
        print(f"app_id = {app_id}")
        for pid in product_ids:
            await dump(client, app_id, pid)
    finally:
        await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())