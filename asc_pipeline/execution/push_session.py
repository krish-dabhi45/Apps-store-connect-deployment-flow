"""Execution Layer: push App Privacy data usages to Iris (the console-only
privacy nutrition label), gated behind a real browser session.

App Privacy has NO public REST endpoint, so it is set on Apple's Iris backend with
the session cookie captured from Chrome. The reconcile diffs the existing data
usages against the target label (one record per (purpose x dataProtection) per
declared data type, same expansion as fastlane's
upload_app_privacy_details_to_app_store), deletes only records outside the label,
creates only the missing ones, then publishes.
"""

from __future__ import annotations

import asyncio
import logging

from ..halt import HaltForHuman
from ..validators import privacy_catalog
from .auth import chrome_session
from .auth.session import SessionAuth, SessionAuthUnavailable
from .iris_client import IrisApiError, IrisClient
from .jobs import Job

log = logging.getLogger(__name__)


async def _push_usages(cookie: str, app_id: str,
                       records: list[tuple[str | None, str | None, str | None]]) -> None:
    client = IrisClient(cookie)
    try:
        # Reconcile by diff, NOT delete-all -> recreate: once a build containing
        # NSUserTrackingUsageDescription is on the app, Apple's Iris backend
        # refuses to DELETE a tracking-protected usage record (409 "Your app
        # indicates that you track users." — fastlane #19781), so records already
        # in the target label must be left in place, never wiped and re-POSTed.
        # Still idempotent: a resume finds an empty diff. Same end state as the
        # old wipe, since create only fills what's missing.
        target = set(records)
        existing = dict(await client.list_data_usages(app_id))  # id -> triple
        # Observed live: Iris can return the records WITHOUT relationship linkage
        # even with ?include, so every triple parses (None, None, None), the diff
        # can't see what a record is, and it degenerates to delete-what-we-can +
        # create-the-rest. That still converges because of the two 409 tolerances
        # below — but say so in the log instead of pretending a real diff ran.
        if existing and all(t == (None, None, None) for t in existing.values()):
            log.warning("privacy: Iris returned no relationship linkage for %d "
                        "records — cannot diff, reconciling by delete+create with "
                        "conflict tolerance", len(existing))
        deleted = 0
        for usage_id, triple in existing.items():
            if triple in target:
                continue
            try:
                await client.delete_data_usage(usage_id)
                deleted += 1
            except IrisApiError as e:
                if e.status != 409:
                    raise
                # Apple refuses some deletes (tracking records once a binary
                # declares ATT). Leaving the record is always safe: if it belongs
                # to the label anyway, the matching create below answers 409
                # "already exists" and is treated as present; if it is stale, an
                # extra record only over-declares, never under-declares.
                log.info("privacy: delete refused for %s — left in place (%s)",
                         usage_id, e.detail() or e)
        missing = target - set(existing.values())
        created = 0
        for category_id, purpose_id, protection_id in missing:
            try:
                await client.create_data_usage(app_id, category_id, purpose_id, protection_id)
                created += 1
            except IrisApiError as e:
                if e.status != 409 or "already exists" not in (e.detail() or "").lower():
                    raise
                # The record is already on the label (invisible to the diff when
                # linkage is missing, or kept by a refused delete) — that IS the
                # desired end state, so a duplicate-create conflict is success.
        # unchanged = target records already present (diffed as present, or the
        # create came back "already exists")
        log.info("privacy: %d records unchanged, %d deleted, %d created",
                 len(target) - created, deleted, created)
        state_id, _ = await client.data_usage_publish_state(app_id)
        await client.set_data_usage_published(state_id, True)
    finally:
        await client.aclose()


async def push_session_handler(job: Job, session: SessionAuth) -> None:
    plan = job.payload["plan"]
    if plan.get("skip_session", True):
        return
    usages = plan.get("privacy_usages", [])
    # Plans built by plan.to_deploy_plan always contain at least the
    # fleet-standard ad-SDK label (privacy_catalog.STANDARD_PRIVACY_USAGES is
    # unioned in unconditionally), so `usages` is never empty for a current
    # plan. The empty case is still handled — privacy_catalog.usage_records([])
    # expands it to a single DATA_NOT_COLLECTED record — because a durable job
    # created before the standard-label merge can resume through this handler
    # with the empty label its plan was built with. skip_session is the only
    # supported way to leave App Privacy untouched.
    # Re-validate the data usages before touching Iris (name/purpose/bool shape).
    findings = privacy_catalog.validate_data_usages("privacy", usages)
    if findings:
        raise HaltForHuman("invalid privacy usages: " + "; ".join(
            f"{f.field}:{f.message}" for f in findings))

    app_id = job.payload.get("app_id")
    if not app_id:
        # PUSH_API runs first and seeds app_id; without it there is nothing to
        # attach privacy to. Halt (not retry) — resume re-enters cleanly.
        raise HaltForHuman("no app_id in job payload — PUSH_API must run before PUSH_SESSION")

    records = privacy_catalog.usage_records(usages)

    try:
        cookie = session.cookie_header()
    except SessionAuthUnavailable:
        cookie = None  # nothing on disk at all — same recovery attempt below

    if cookie is not None:
        try:
            await _push_usages(cookie, app_id, records)
            return
        except IrisApiError as e:
            if e.status != 401:
                # Surface Apple's specific `detail` (permission, bad token, ...)
                # instead of a bare status, same as app creation.
                raise HaltForHuman(f"Iris privacy push failed: {e.detail() or e}") from e
            # 401 = the cookie on disk is dead, not a code/permission problem —
            # fall through to recovery below instead of halting immediately.

    # No valid cookie on disk, or Apple just rejected it (401). Recover
    # directly from the user's own, already-open Chrome before giving up —
    # this is a blocking subprocess+SQLite read, so it runs off the event loop.
    if not await asyncio.to_thread(chrome_session.recover, session.state_path):
        raise HaltForHuman(
            "Iris privacy push failed: no valid App Store Connect session on "
            "disk, and none found in your open Chrome either. Log in to "
            "https://appstoreconnect.apple.com in Chrome (finish 2FA if asked), "
            "then re-run — or run "
            "`python -m asc_pipeline.execution.auth.chrome_session`.")

    try:
        cookie = session.cookie_header()
    except SessionAuthUnavailable as e:
        # Recovery reported success but the file it wrote isn't readable —
        # a real bug, not an auth problem, so this should not read as "log in
        # again" to the human.
        raise HaltForHuman(f"session recovered from Chrome but unreadable: {e}") from e

    try:
        await _push_usages(cookie, app_id, records)
    except IrisApiError as e:
        raise HaltForHuman(
            f"Iris privacy push failed even after recovering a fresh session "
            f"from Chrome: {e.detail() or e}") from e
