"""App-record provisioning — the pre-deploy node that guarantees the app exists.

Runs concurrently with manufacture (both consume only validated input, so neither
blocks the other), which keeps this off the critical path: the REST find is a
single fast GET overlapped with LLM latency, and creation happens only for a
genuinely new app.

Idempotent by design, mirroring the deploy phases: REST find-by-bundle first; if
missing, create on the Iris backend; then a REST read-back so everything
downstream stays on the JWT client. A crash between create and read-back re-enters
cleanly — the find guard returns the id and creation is skipped.
"""

from __future__ import annotations

import asyncio

from ..halt import PipelineHalt
from .asc_client import AscClient
from .iris_client import IrisApiError, IrisClient

# App platforms (IOS/MAC_OS/TV_OS/VISION_OS) map onto the narrower BundleIdPlatform
# enum (IOS/MAC_OS/UNIVERSAL, spec-verified) used when registering the identifier.
# tvOS/visionOS bundle ids register as UNIVERSAL.
_BUNDLE_PLATFORM = {"IOS": "IOS", "MAC_OS": "MAC_OS", "TV_OS": "UNIVERSAL",
                    "VISION_OS": "UNIVERSAL"}


async def _wait_for_app_id(
    asc: AscClient, bundle_id: str, *, attempts: int, interval: float, sleep,
) -> str | None:
    """Poll the REST find-by-bundle until the just-created app propagates, or the
    budget runs out. Apple's public REST API lags the Iris create by a few seconds
    (sometimes longer), so a single immediate read-back almost always misses — we
    wait instead of halting on the first miss."""
    for i in range(attempts):
        app_id = await asc.find_app_id(bundle_id)
        if app_id:
            return app_id
        if i < attempts - 1:
            await sleep(interval)
    return None


async def ensure_app(
    asc: AscClient,
    iris: IrisClient | None,
    *,
    bundle_id: str,
    name: str,
    sku: str,
    primary_locale: str,
    platform: str,
    version_string: str,
    readback_attempts: int = 20,
    readback_interval: float = 3.0,
    sleep=asyncio.sleep,
) -> str:
    """Return the app resource id, creating the record if it does not exist.

    Raises PipelineHalt (never counts against a retry cap — this is a pre-stage,
    not a deploy phase) when the app is missing and cannot be created.
    """
    app_id = await asc.find_app_id(bundle_id)
    if app_id:
        return app_id

    if iris is None:
        # Reached only when the in-flow session step was skipped (Enter at the
        # prompt) or stdin was non-interactive with no session on disk. The run
        # itself asks for the session; there is no separate command to run.
        raise PipelineHalt("provision", [
            f"no app exists for bundleId {bundle_id!r} and app creation was skipped "
            f"(no App Store Connect session provided). Re-run and paste the Cookie "
            f"header when prompted, or set APPLE_SESSION_STATE_PATH in .env to a "
            f"saved session. An app that already exists is reused with no session."])
    if not name:
        raise PipelineHalt("provision", [
            f"app.name is required to create a new app record for {bundle_id!r} "
            f"(the generated store name is reconciled later during deploy)"])

    # The bundle id must be registered before Iris will attach an app to it.
    # Idempotent: register only when the identifier is not already present.
    if not await asc.find_bundle_id_resource(bundle_id):
        await asc.register_bundle_id(
            bundle_id, name, _BUNDLE_PLATFORM.get(platform, "UNIVERSAL"))

    try:
        await iris.create_app(
            name=name, bundle_id=bundle_id, sku=sku, primary_locale=primary_locale,
            platforms=[platform], version_string=version_string)
    except IrisApiError as e:
        # Surface Apple's own `detail` — the JSON:API `code`/`title` are generic
        # (DUPLICATE.DIFFERENT_ACCOUNT covers "app name already taken", "SKU in
        # use", etc.), while `detail` names the actual cause and `source.pointer`
        # the offending field. Don't guess which attribute it is — Apple says.
        detail = e.detail()
        raise PipelineHalt("provision", [
            f"Apple rejected the app create for {bundle_id!r}: {detail}"
            if detail else str(e)]) from e

    # Read back on the JWT REST client so downstream phases never depend on Iris.
    # Apple propagates the new app to the REST API a few seconds after the Iris
    # create, so poll for it rather than halting on the first (near-certain) miss.
    app_id = await _wait_for_app_id(
        asc, bundle_id, attempts=readback_attempts, interval=readback_interval,
        sleep=sleep)
    if not app_id:
        raise PipelineHalt("provision", [
            f"created the app for {bundle_id!r} but it did not become visible via "
            f"the REST API within ~{readback_attempts * readback_interval:.0f}s — "
            f"re-run to resume once Apple has propagated it"])
    return app_id
