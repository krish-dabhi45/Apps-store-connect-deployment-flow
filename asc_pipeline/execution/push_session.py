"""Execution Layer: push App Privacy data usages to Iris (the console-only
privacy nutrition label), gated behind a real browser session.

App Privacy has NO public REST endpoint, so it is set on Apple's Iris backend with
the session cookie captured from Chrome. The reconcile mirrors fastlane's
upload_app_privacy_details_to_app_store: delete every existing data usage, POST one
record per (purpose x dataProtection) per declared data type, then publish.
"""

from __future__ import annotations

import asyncio

from ..halt import HaltForHuman
from ..validators import privacy_catalog
from .auth import chrome_session
from .auth.session import SessionAuth, SessionAuthUnavailable
from .iris_client import IrisApiError, IrisClient
from .jobs import Job


async def _push_usages(cookie: str, app_id: str,
                       records: list[tuple[str | None, str | None, str | None]]) -> None:
    client = IrisClient(cookie)
    try:
        # Delete-all -> recreate is what the console does; it keeps the push
        # idempotent (a resume rebuilds the exact set) without diffing records.
        for usage_id in await client.list_data_usage_ids(app_id):
            await client.delete_data_usage(usage_id)
        for category_id, purpose_id, protection_id in records:
            await client.create_data_usage(app_id, category_id, purpose_id, protection_id)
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
