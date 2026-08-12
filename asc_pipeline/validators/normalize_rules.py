"""Agent-3 Field Normalizer output validation.

releaseType enum verified against ASC OpenAPI (AppStoreVersion.releaseType =
MANUAL / AFTER_APPROVAL / SCHEDULED). Territories are ISO 3166-1 alpha-3 uppercase
or the "ALL" sentinel. Dates are ISO 8601 (YYYY-MM-DD). pricePoint amount is a
decimal string.
"""

from __future__ import annotations

import datetime as _dt
import re

from .semantic import Finding

RELEASE_TYPES = frozenset({"MANUAL", "AFTER_APPROVAL", "SCHEDULED"})
_ALPHA3 = re.compile(r"^[A-Z]{3}$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DECIMAL = re.compile(r"^\d+\.\d{2}$")


def validate_normalized(obj) -> list[Finding]:
    if not isinstance(obj, dict):
        return [Finding("normalized", "not_object", "expected an object")]
    findings: list[Finding] = []

    # copyright: string matching the template, or null.
    cr = obj.get("copyright")
    if cr is not None and (not isinstance(cr, str) or "All rights reserved" not in cr):
        findings.append(Finding("copyright", "bad_format", "must match the copyright template or be null"))

    rt = obj.get("releaseType")
    if rt not in RELEASE_TYPES:
        findings.append(Finding("releaseType", "bad_enum", f"{rt!r} not in {sorted(RELEASE_TYPES)}"))

    srd = obj.get("scheduledReleaseDate")
    if rt == "SCHEDULED":
        if not isinstance(srd, str) or not _ISO_DATE.match(srd):
            findings.append(Finding("scheduledReleaseDate", "bad_date", "SCHEDULED requires YYYY-MM-DD"))
        elif srd < _dt.date.today().isoformat():
            findings.append(Finding("scheduledReleaseDate", "past_date", f"{srd} is in the past"))
    elif srd is not None:
        findings.append(Finding("scheduledReleaseDate", "must_be_null", "only SCHEDULED may set a date"))

    terr = obj.get("territories")
    if terr is not None and terr != "ALL":
        if not isinstance(terr, list) or not terr:
            findings.append(Finding("territories", "bad_shape", "must be null, \"ALL\", or a non-empty list"))
        else:
            for t in terr:
                if not isinstance(t, str) or not _ALPHA3.match(t):
                    findings.append(Finding("territories", "bad_code", f"{t!r} is not an alpha-3 code"))

    pp = obj.get("pricePoint")
    if pp is not None:
        if not isinstance(pp, dict):
            findings.append(Finding("pricePoint", "not_object", "must be an object or null"))
        else:
            if not isinstance(pp.get("amount"), str) or not _DECIMAL.match(pp.get("amount", "")):
                findings.append(Finding("pricePoint.amount", "bad_amount", "amount must be a decimal string like \"0.00\""))
            if not isinstance(pp.get("baseTerritory"), str) or not _ALPHA3.match(pp.get("baseTerritory", "")):
                findings.append(Finding("pricePoint.baseTerritory", "bad_code", "baseTerritory must be alpha-3"))
            if not isinstance(pp.get("currency"), str):
                findings.append(Finding("pricePoint.currency", "missing", "currency required"))
    return findings
