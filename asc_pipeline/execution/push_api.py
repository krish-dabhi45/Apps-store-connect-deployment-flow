"""Execution Layer: push the assembled plan to the ASC API.

Idempotent via read-back reconcile, so a resume never double-applies. Records
`app_id`/`version_id` back into the job payload so the poller and the manual
submit step can find them.
"""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal

from ..halt import HaltForHuman, RetriableError
from .asc_client import AscApiError, AscClient
from .jobs import Job

log = logging.getLogger(__name__)


def _product_taken_halt(product_id: str, cause: Exception) -> HaltForHuman:
    return HaltForHuman(
        f"product ID {product_id!r} is already registered in your App Store "
        f"Connect account but not in THIS app, so it cannot be created or reused "
        f"here. Apple reserves product IDs permanently and account-wide — a "
        f"deleted product keeps its ID, and an ID used by another app is never "
        f"available elsewhere. Resuming reuses this same id and will hit the "
        f"identical error. Fix: set a new, never-used product_id in the input and "
        f"run a fresh deploy from the form (not resume).")


async def _find_or_create(*, product_id: str, find, create):
    """Idempotent get-or-create for a product (IAP or subscription), robust to
    every 'already used' scenario, not one error string:

      - exists in THIS app (any group)  -> `find` returns it, reuse it.
      - not there yet                    -> `create` makes it.
      - a concurrent run just made it    -> create 409s, the re-`find` locates it.
      - taken in ANOTHER app / by a
        deleted product                  -> create 409s AND re-`find` still misses
                                            (Apple won't let this app have it) ->
                                            HaltForHuman with the one real fix.

    Any create error that is NOT a 409 conflict is a different failure and is left
    to propagate as the retriable AscApiError it is. Detection keys on the 409
    status of a create (a create returning Conflict == the id is taken), so it
    does not depend on Apple's exact wording."""
    found = await find()
    if found:
        log.info("product %s: skipped create (already exists as %s)", product_id, found)
        return found
    try:
        created = await create()
        log.info("product %s: created (%s)", product_id, created)
        return created
    except AscApiError as e:
        if e.status != 409:
            raise
        found = await find()          # race, or confirm the collision
        if found:
            log.info("product %s: created concurrently elsewhere — reusing %s",
                     product_id, found)
            return found
        raise _product_taken_halt(product_id, e) from e


async def push_api_handler(job: Job, client: AscClient) -> None:
    plan = job.payload["plan"]
    # ensure_app_stage resolves/creates the app before deploy and seeds app_id into
    # the payload, so the common path skips this lookup entirely. Fall back to a
    # live find (and the human-gate halt) when it was not pre-resolved — e.g. a
    # job created without the pre-stage, or a resume after payload trimming.
    app_id = job.payload.get("app_id") or await client.find_app_id(plan["bundle_id"])
    if not app_id:
        # Not retriable: the ASC public API cannot create an app record, so
        # re-issuing the lookup returns the same empty result until the app is
        # created. Halt as a human gate (no retry-cap burn); resume re-enters this
        # phase cleanly once the app exists.
        raise HaltForHuman(
            f"no app found for bundleId {plan['bundle_id']!r} — create the app "
            f"in App Store Connect (or upload its first build) so the record "
            f"exists, then re-run to resume at PUSH_API")

    # The five branches below are independent once the app id is known, and each
    # branch's per-locale reconciles are independent, so they run concurrently.
    # content/app-info/version writes are idempotent read-back reconciles; pricing
    # and availability are POST-supersede endpoints (no PATCH exists), so each is
    # guarded to only create when the live state differs. Either way a partial
    # failure + resume is safe.

    async def content_rights_branch() -> None:
        await client.reconcile("apps", app_id, {"contentRightsDeclaration": plan["content_rights_declaration"]})

    async def app_info_branch() -> None:
        app_info_id = await client.primary_app_info_id(app_id)
        existing = await client.app_info_localizations(app_info_id)

        async def one(loc: str, attrs: dict) -> None:
            # `existing` already carries each locale's live attributes, so pass them
            # as `current` instead of making reconcile re-read the resource.
            loc_id, current = existing.get(loc) or \
                await client.create_app_info_localization(app_info_id, loc, attrs)
            await client.reconcile("appInfoLocalizations", loc_id, attrs, current=current)

        async def age_rating() -> None:
            if not plan.get("age_rating"):
                return
            decl = await client.age_rating_declaration(app_info_id)
            if decl:
                # Pass `current` from the relationship read — reconcile must NOT
                # re-read via GET /v1/ageRatingDeclarations/{id}, which Apple 403s.
                decl_id, current = decl
                await client.reconcile("ageRatingDeclarations", decl_id,
                                       plan["age_rating"], current=current)

        async def category() -> None:
            # Required for review submission — Apple 409s the submission item
            # while the appInfo has no primaryCategory.
            if plan.get("primary_category"):
                await client.set_primary_category(app_info_id, plan["primary_category"])

        await asyncio.gather(
            age_rating(), category(),
            *(one(loc, a) for loc, a in plan["app_info_localizations"].items()))

    async def version_branch() -> str:
        # Reconcile versionString too, so a reused editable version is aligned to
        # the plan rather than silently keeping a different number.
        version_id, version_current = await client.editable_version_id(app_id, plan["platform"]) \
            or await client.create_version(app_id, plan["platform"], plan["version"]["versionString"])
        # releaseType (Agent-3 output) is a version attribute. earliestReleaseDate
        # for SCHEDULED is deferred — Apple wants a date-time and normalizes the
        # timezone, which the read-back reconcile can't safely compare yet.
        await client.reconcile("appStoreVersions", version_id, {
            "versionString": plan["version"]["versionString"],
            "copyright": plan["version"]["copyright"],
            "releaseType": plan.get("release_type", "MANUAL"),
        }, current=version_current)
        existing = await client.version_localizations(version_id)

        async def one(loc: str, attrs: dict) -> None:
            loc_id, current = existing.get(loc) or \
                await client.create_version_localization(version_id, loc, attrs)
            await client.reconcile("appStoreVersionLocalizations", loc_id, attrs, current=current)

        await asyncio.gather(*(one(loc, a) for loc, a in plan["version_localizations"].items()))
        # Review contact/demo/notes live on the version; required for review
        # submission just like primaryCategory. An incomplete contact block is
        # skipped (not failed): the deploy still succeeds, and the submission
        # preflight reports exactly what is missing.
        rd = plan.get("review_details")
        if rd and not await client.upsert_review_details(version_id, rd):
            log.warning("review details NOT pushed — %s; submission stays blocked "
                        "until fixed in the input", "; ".join(client.review_details_blockers(rd)))
        return version_id

    async def pricing_branch() -> None:
        # A price tier is a price point matched by its decimal customerPrice — free
        # ("0.00") is not special. POST supersedes the schedule, so only create
        # when the desired amount is not already the app's manual price.
        pp = plan.get("price_point")
        if not pp:
            return
        territory, amount = pp["baseTerritory"], pp["amount"]
        current = await client.current_base_price(app_id, territory)
        if current is not None and Decimal(current) == Decimal(amount):
            log.info("price: skipped (already %s %s)", amount, territory)
            return
        log.info("price: updating %s -> %s %s", current, amount, territory)
        point_id = await client.resolve_price_point_id(app_id, territory, amount)
        if not point_id:
            raise RetriableError(f"no {territory} price point matches amount {amount!r}")
        await client.create_app_price_schedule(app_id, territory, point_id)

    async def availability_branch() -> None:
        # territories: None = leave availability untouched; "ALL" = every territory
        # + open to new ones; a list = exactly those. POST supersedes, so only
        # create when the live territory set / new-territory flag differs.
        terr = plan.get("territories")
        if not terr:
            return
        if terr == "ALL":
            desired = set(await client.all_territory_ids())
            new_flag = True
        else:
            desired = set(terr)
            new_flag = False
        _aid, current, current_new = await client.current_availability(app_id)
        if current == desired and current_new == new_flag:
            log.info("availability: skipped (%d territories unchanged)", len(desired))
            return
        log.info("availability: updating %d -> %d territories",
                 len(current or ()), len(desired))
        await client.create_app_availability(app_id, sorted(desired), new_flag)

    async def products_branch() -> None:
        # Create + price real IAPs and subscriptions. Idempotent: find-by-productId
        # first, and skip pricing when a price already exists, so a resume never
        # double-creates. Verified flows: IAP = create -> price schedule;
        # subscription = group (+ group localization) -> subscription ->
        # availability -> UPFRONT price -> localization -> review screenshot.
        # The last two are not optional polish: without them Apple keeps the
        # subscription in MISSING_METADATA, where it cannot be added to a review
        # submission at all.
        prods = plan.get("products") or {}
        iaps = prods.get("in_app_purchases") or []
        subs = prods.get("subscriptions") or []
        if not (iaps or subs):
            return
        base = prods.get("base_territory") or "USA"
        locale = next(iter(plan.get("version_localizations") or {}), "en-US")

        async def one_iap(p: dict) -> None:
            iap_id = await _find_or_create(
                product_id=p["product_id"],
                find=lambda: client.find_in_app_purchase(app_id, p["product_id"]),
                create=lambda: client.create_in_app_purchase(
                    app_id, p["name"], p["product_id"], p["type"]))
            if await client.iap_has_price(iap_id):
                log.info("product %s: price skipped (already set)", p["product_id"])
            else:
                pp = await client.resolve_iap_price_point_id(iap_id, base, p["price"])
                if not pp:
                    raise RetriableError(f"no {base} IAP price point for {p['price']!r} ({p['product_id']})")
                log.info("product %s: setting price %s %s", p["product_id"], p["price"], base)
                await client.create_iap_price_schedule(iap_id, base, pp)

        tasks = [one_iap(p) for p in iaps]
        if subs:
            group_id = await client.find_subscription_group(app_id, prods["subscription_group"]) \
                or await client.create_subscription_group(app_id, prods["subscription_group"])
            all_terr = await client.all_territory_ids()
            await client.upsert_subscription_group_localization(
                group_id, locale,
                prods.get("subscription_group_name") or prods["subscription_group"])

            async def one_sub(p: dict) -> None:
                sub_id = await _find_or_create(
                    product_id=p["product_id"],
                    find=lambda: client.find_subscription_in_app(app_id, p["product_id"]),
                    create=lambda: client.create_subscription(
                        group_id, p["name"], p["product_id"], p["period"]))
                # Availability (enables the UPFRONT plan) must exist before pricing.
                if not await client.subscription_has_availability(sub_id):
                    await client.create_subscription_availability(sub_id, all_terr)
                if await client.subscription_has_price(sub_id):
                    log.info("product %s: price skipped (already set)", p["product_id"])
                else:
                    pp = await client.resolve_subscription_price_point_id(sub_id, base, p["price"], "UPFRONT")
                    if not pp:
                        raise RetriableError(f"no {base} subscription price point for {p['price']!r} ({p['product_id']})")
                    log.info("product %s: setting price %s %s", p["product_id"], p["price"], base)
                    await client.create_subscription_price(sub_id, pp, "UPFRONT")
                await client.upsert_subscription_localization(
                    sub_id, locale, p.get("display_name") or p["name"], p.get("description", ""))
                # The premium/paywall screenshot App Review sees. Missing input is a
                # warning, not a failure — the deploy still lands everything else and
                # the submit preflight names the exact product that stays unsubmittable.
                shot = p.get("review_screenshot")
                if shot:
                    await client.upload_subscription_review_screenshot(sub_id, shot)
                else:
                    log.warning("no products.subscriptions[].review_screenshot for %s — "
                                "Apple keeps it MISSING_METADATA and it cannot be added "
                                "to the review submission", p["product_id"])

            tasks += [one_sub(p) for p in subs]
        await asyncio.gather(*tasks)

    _, _, version_id, _, _, _ = await asyncio.gather(
        content_rights_branch(), app_info_branch(), version_branch(),
        pricing_branch(), availability_branch(), products_branch())

    # Screenshots — uploaded AFTER version_branch so the primary-locale version
    # localization exists. Idempotent: skip a display-type set that already has
    # screenshots, so a resume never re-uploads a set that succeeded. A set
    # where every screenshot FAILED processing (e.g. wrong pixel dimensions) is
    # cleared first so the resume actually retries instead of skipping forever.
    shots = (plan.get("media") or {}).get("screenshots") or []
    if any(s.get("files") for s in shots):
        primary_locale = next(iter(plan.get("version_localizations") or {}), None)
        locs = await client.version_localizations(version_id)
        loc_id = (locs.get(primary_locale) or (None,))[0]
        if loc_id:
            for s in shots:
                if not s.get("files"):
                    continue
                set_id = await client.find_or_create_screenshot_set(loc_id, s["display_type"])
                await client.clear_failed_screenshots(set_id)
                if await client.screenshot_set_count(set_id) == 0:
                    for f in s["files"]:
                        await client.upload_screenshot(set_id, f)

    job.payload["app_id"] = app_id
    job.payload["version_id"] = version_id
