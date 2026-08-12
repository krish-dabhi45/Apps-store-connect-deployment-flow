"""Execution Layer: push App Privacy data usages to Iris (the console-only
privacy session), gated behind a real browser session.
"""

from __future__ import annotations

from ..halt import HaltForHuman
from ..validators import privacy_catalog
from .auth.session import SessionAuth, SessionAuthUnavailable
from .jobs import Job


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
