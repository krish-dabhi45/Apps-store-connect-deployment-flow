"""Poll appVersionState until READY_FOR_DISTRIBUTION (or timeout).

Reads `appVersionState` — the enum that carries READY_FOR_DISTRIBUTION — NOT the
legacy `appStoreState`. Clock/sleep are injectable for offline tests.
"""

from __future__ import annotations

import asyncio
import time

from ..validators.spec import SUCCESS_APP_VERSION_STATE
from .asc_client import AscClient


class PollTimeout(RuntimeError):
    pass


async def poll_until_ready(
    client: AscClient,
    version_id: str,
    interval_seconds: float,
    timeout_seconds: float,
    clock=time.monotonic,
    sleep=asyncio.sleep,
) -> str:
    start = clock()
    while True:
        state = await client.app_version_state(version_id)
        if state == SUCCESS_APP_VERSION_STATE:
            return state
        if clock() - start >= timeout_seconds:
            raise PollTimeout(f"appVersionState={state!r} after {timeout_seconds}s")
        await sleep(interval_seconds)


async def wait_for_build_valid(
    client: AscClient,
    app_id: str,
    version_string: str,
    interval_seconds: float,
    timeout_seconds: float,
    clock=time.monotonic,
    sleep=asyncio.sleep,
) -> dict | None:
    """Poll the newest build for `version_string` until it reaches VALID — the
    equivalent of fastlane's wait_for_build_processing, the step that keeps a
    just-uploaded build from 409ing the review submission while it is still
    PROCESSING. Returns the build dict once VALID, or the last-observed build
    (a non-VALID {"id","state"}, or None if nothing was ever uploaded) on
    timeout, so the caller can report the exact terminal state."""
    start = clock()
    while True:
        build = await client.newest_build(app_id, version_string)
        if build and build.get("state") == "VALID":
            return build
        if clock() - start >= timeout_seconds:
            return build
        await sleep(interval_seconds)
