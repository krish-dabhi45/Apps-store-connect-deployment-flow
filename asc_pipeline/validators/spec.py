"""Runtime reader for the vendored App Store Connect OpenAPI spec.

Never hardcode an enum. Enums (categories, territories, review/release types,
version states) are read from resources/openapi/latest.json at load time so a
`latest.json` refresh updates the validator with no code change.

Verified against latest.json (openapi 3.0.1, info.version 4.4.1, 966 paths):
  - Metadata field NAMES are present; length limits are NOT (see limits.py).
  - Two distinct version-state enums exist:
        AppStoreVersionState  -> attribute `appStoreState`  (legacy; terminal-live = READY_FOR_SALE)
        AppVersionState       -> attribute `appVersionState` (has READY_FOR_DISTRIBUTION)
    The pipeline's success signal READY_FOR_DISTRIBUTION belongs to AppVersionState.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path

_SPEC_PATH = Path(__file__).resolve().parent.parent / "resources" / "openapi" / "latest.json"

# Success signal — the value the deploy poller waits for, on the appVersionState attribute.
SUCCESS_APP_VERSION_STATE = "READY_FOR_DISTRIBUTION"


@cache
def _spec() -> dict:
    return json.loads(_SPEC_PATH.read_text())


@cache
def enum(schema_name: str) -> tuple[str, ...]:
    """Return the enum values of a named component schema, e.g. enum('AppVersionState')."""
    schemas = _spec()["components"]["schemas"]
    if schema_name not in schemas:
        raise KeyError(f"schema {schema_name!r} not in OpenAPI spec")
    values = schemas[schema_name].get("enum")
    if values is None:
        raise ValueError(f"schema {schema_name!r} is not an enum")
    return tuple(values)


def spec_version() -> str:
    return _spec()["info"]["version"]
