"""Execution Layer: push the assembled plan to the ASC API.

Idempotent via read-back reconcile, so a resume never double-applies. Records
`app_id`/`version_id` back into the job payload so the poller and the manual
submit step can find them.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

from ..halt import HaltForHuman, RetriableError
from .asc_client import AscClient
from .jobs import Job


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

        await asyncio.gather(
            age_rating(), *(one(loc, a) for loc, a in plan["app_info_localizations"].items()))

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
            return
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
            return
        await client.create_app_availability(app_id, sorted(desired), new_flag)

    _, _, version_id, _, _ = await asyncio.gather(
        content_rights_branch(), app_info_branch(), version_branch(),
        pricing_branch(), availability_branch())

    job.payload["app_id"] = app_id
    job.payload["version_id"] = version_id
