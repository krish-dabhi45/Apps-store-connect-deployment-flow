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
