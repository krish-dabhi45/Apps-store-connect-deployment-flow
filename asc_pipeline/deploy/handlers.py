"""Deploy phase handlers — bind the state machine to real work.

Each handler is idempotent via read-back reconcile, so a resume never
double-applies. `push_api` records `app_id`/`version_id` back into the job payload
so the poller and the manual submit step can find them.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from functools import partial

from ..auth.session import SessionAuth, SessionAuthUnavailable
from ..validators import limits, privacy_catalog, semantic
from .asc_client import AscClient
from .jobs import Job, Phase
from .state_machine import HaltForHuman, Handler, RetriableError


class ValidationBlocked(HaltForHuman):
    """Invalid content found pre-push — a human must fix the input."""


async def validate_handler(job: Job) -> None:
    """This is the architecture diagram's Output Validator: it runs on the
    already-assembled plan (Passthrough + CI version + Agent-1/2/3 outputs,
    joined in deploy/plan.py::to_deploy_plan), immediately before the
    Execution Layer (push_api_handler/push_session_handler below).

    Diagram lists 4 Output Validator checks; 2 are covered here, 2 are
    deliberately NOT implemented (not silently skipped — see below):
      - char/byte limits              -> check_char_limit / check_keywords_bytes
      - keyword-name redundancy       -> check_keyword_name_redundancy
      - enum values vs Apple's catalog -> already enforced earlier, inside each
        agent's own repair loop (age_rating.validate_age_rating for Agent-1,
        privacy_catalog.validate_data_usages for Agent-2, re-checked again in
        push_session_handler right before the Iris push); not duplicated here
        because the plan dict no longer carries the raw enum-bearing shape.
      - Bundle ID + Version + Build string match vs a real Xcode project ->
        NOT implemented. This pipeline's only input boundary is input.json;
        it has no filesystem access to an Xcode project or a signed build
        artifact to diff against. Would need a new `--xcode-project` input
        before this check could exist without guessing.
    """
    plan = job.payload["plan"]
    findings: list[semantic.Finding] = []
    if not plan.get("primary_category"):
        findings.append(semantic.Finding("primary_category", "missing", "no category"))
    for loc, a in plan["app_info_localizations"].items():
        findings += semantic.check_char_limit(f"{loc}.name", a["name"], limits.NAME_MAX_CHARS)
        findings += semantic.check_char_limit(f"{loc}.subtitle", a.get("subtitle", ""), limits.SUBTITLE_MAX_CHARS)
        findings += semantic.check_curse_words(f"{loc}.name", a["name"])
    for loc, a in plan["version_localizations"].items():
        findings += semantic.check_char_limit(f"{loc}.description", a["description"], limits.DESCRIPTION_MAX_CHARS)
        findings += semantic.check_keywords_bytes(f"{loc}.keywords", a.get("keywords", ""))
        findings += semantic.check_char_limit(f"{loc}.promotionalText", a.get("promotionalText", ""), limits.PROMOTIONAL_TEXT_MAX_CHARS)
        findings += semantic.check_char_limit(f"{loc}.whatsNew", a.get("whatsNew", ""), limits.WHATS_NEW_MAX_CHARS)
        name = plan["app_info_localizations"].get(loc, {}).get("name", "")
        findings += semantic.check_keyword_name_redundancy(f"{loc}.keywords", name, a.get("keywords", ""))
    if findings:
        raise ValidationBlocked("; ".join(f"{f.field}:{f.message}" for f in findings))


async def push_api_handler(job: Job, client: AscClient) -> None:
    plan = job.payload["plan"]
    app_id = await client.find_app_id(plan["bundle_id"])
    if not app_id:
        raise RetriableError(f"no app found for bundleId {plan['bundle_id']!r}")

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
            decl_id = await client.age_rating_declaration_id(app_info_id)
            if decl_id:
                await client.reconcile("ageRatingDeclarations", decl_id, plan["age_rating"])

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


async def push_session_handler(job: Job, session: SessionAuth) -> None:
    plan = job.payload["plan"]
    if plan.get("skip_session", True):
        return
    usages = plan.get("privacy_usages", [])
    if not usages:
        return  # nothing to push
    # Re-validate the Agent-2 data usages before touching Iris (name/purpose shape).
    findings = privacy_catalog.validate_data_usages("privacy", usages)
    if findings:
        raise HaltForHuman("invalid privacy usages: " + "; ".join(f"{f.field}:{f.message}" for f in findings))
    try:
        session.ensure_authenticated()
    except SessionAuthUnavailable as e:
        raise HaltForHuman(str(e)) from e
    # Live Iris push (delete-all -> create each -> publish) goes here once a
    # persisted session exists. The validated `usages` are the payload.
    raise HaltForHuman("Iris privacy push not yet wired for live sessions")


def build_handlers(client: AscClient, session: SessionAuth) -> dict[Phase, Handler]:
    return {
        Phase.VALIDATE: validate_handler,
        Phase.PUSH_API: partial(push_api_handler, client=client),
        Phase.PUSH_SESSION: partial(push_session_handler, session=session),
    }
