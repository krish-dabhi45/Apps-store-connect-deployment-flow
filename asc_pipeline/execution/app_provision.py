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

from ..halt import PipelineHalt
from .asc_client import AscClient
from .iris_client import IrisApiError, IrisClient

# App platforms (IOS/MAC_OS/TV_OS/VISION_OS) map onto the narrower BundleIdPlatform
# enum (IOS/MAC_OS/UNIVERSAL, spec-verified) used when registering the identifier.
# tvOS/visionOS bundle ids register as UNIVERSAL.
_BUNDLE_PLATFORM = {"IOS": "IOS", "MAC_OS": "MAC_OS", "TV_OS": "UNIVERSAL",
                    "VISION_OS": "UNIVERSAL"}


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
        raise PipelineHalt("provision", [str(e)]) from e

    # Read back on the JWT REST client so downstream phases never depend on Iris.
    app_id = await asc.find_app_id(bundle_id)
    if not app_id:
        raise PipelineHalt("provision", [
            f"created the app for {bundle_id!r} but it is not yet visible via the "
            f"REST API — re-run to resume once Apple has propagated it"])
    return app_id
