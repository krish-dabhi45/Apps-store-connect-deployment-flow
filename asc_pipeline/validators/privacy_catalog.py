"""Apple App Privacy taxonomy — the developer-facing data-type and purpose NAMES.

Agent-2 emits Apple's published names (e.g. "Email Address", "App Functionality")
plus linkedToIdentity / usedForTracking booleans. The deploy session phase maps
these names to the live Iris catalog token ids (appDataUsageCategories /
appDataUsagePurposes) when it pushes — the token catalog is fetched live, so it
is not hardcoded here.

Names are Apple's published App Privacy "Data types" and "Purposes"; the tokenized
forms were confirmed against App-Store-Connect-CLI internal/web/privacy.go
(e.g. "Email Address" -> EMAIL_ADDRESS, "App Functionality" -> APP_FUNCTIONALITY).
"""

from __future__ import annotations

from .semantic import Finding

PURPOSE_NAMES = frozenset({
    "Third-Party Advertising", "Developer's Advertising or Marketing", "Analytics",
    "Product Personalization", "App Functionality", "Other Purposes",
})

DATA_TYPE_NAMES = frozenset({
    # Contact Info
    "Name", "Email Address", "Phone Number", "Physical Address", "Other User Contact Info",
    # Health & Fitness
    "Health", "Fitness",
    # Financial Info
    "Payment Info", "Credit Info", "Other Financial Info",
    # Location
    "Precise Location", "Coarse Location",
    # Sensitive Info / Contacts
    "Sensitive Info", "Contacts",
    # User Content
    "Emails or Text Messages", "Photos or Videos", "Audio Data", "Gameplay Content",
    "Customer Support", "Other User Content",
    # History
    "Browsing History", "Search History",
    # Identifiers / Purchases
    "User ID", "Device ID", "Purchase History",
    # Usage Data / Diagnostics / Other
    "Product Interaction", "Advertising Data", "Other Usage Data",
    "Crash Data", "Performance Data", "Other Diagnostic Data", "Other Data Types",
})


# Apple's fixed token ids for each published name. These are global constants (the
# GET appDataUsageCategories/Purposes catalogs return entries whose `id` IS the
# token), used verbatim by fastlane's upload_app_privacy_details_to_app_store, so
# they are matched by name here rather than re-fetched. Irregular forms
# ("Other User Contact Info" -> OTHER_CONTACT_INFO, "Developer's Advertising or
# Marketing" -> DEVELOPERS_ADVERTISING) are why this is an explicit table.
CATEGORY_IDS = {
    "Name": "NAME", "Email Address": "EMAIL_ADDRESS", "Phone Number": "PHONE_NUMBER",
    "Physical Address": "PHYSICAL_ADDRESS", "Other User Contact Info": "OTHER_CONTACT_INFO",
    "Health": "HEALTH", "Fitness": "FITNESS",
    "Payment Info": "PAYMENT_INFO", "Credit Info": "CREDIT_INFO",
    "Other Financial Info": "OTHER_FINANCIAL_INFO",
    "Precise Location": "PRECISE_LOCATION", "Coarse Location": "COARSE_LOCATION",
    "Sensitive Info": "SENSITIVE_INFO", "Contacts": "CONTACTS",
    "Emails or Text Messages": "EMAILS_OR_TEXT_MESSAGES", "Photos or Videos": "PHOTOS_OR_VIDEOS",
    "Audio Data": "AUDIO_DATA", "Gameplay Content": "GAMEPLAY_CONTENT",
    "Customer Support": "CUSTOMER_SUPPORT", "Other User Content": "OTHER_USER_CONTENT",
    "Browsing History": "BROWSING_HISTORY", "Search History": "SEARCH_HISTORY",
    "User ID": "USER_ID", "Device ID": "DEVICE_ID", "Purchase History": "PURCHASE_HISTORY",
    "Product Interaction": "PRODUCT_INTERACTION", "Advertising Data": "ADVERTISING_DATA",
    "Other Usage Data": "OTHER_USAGE_DATA",
    "Crash Data": "CRASH_DATA", "Performance Data": "PERFORMANCE_DATA",
    "Other Diagnostic Data": "OTHER_DIAGNOSTIC_DATA", "Other Data Types": "OTHER_DATA_TYPES",
}

PURPOSE_IDS = {
    "Third-Party Advertising": "THIRD_PARTY_ADVERTISING",
    "Developer's Advertising or Marketing": "DEVELOPERS_ADVERTISING",
    "Analytics": "ANALYTICS", "Product Personalization": "PRODUCT_PERSONALIZATION",
    "App Functionality": "APP_FUNCTIONALITY", "Other Purposes": "OTHER_PURPOSES",
}

# appDataUsageDataProtections token ids.
LINKED_TO_YOU = "DATA_LINKED_TO_YOU"
NOT_LINKED_TO_YOU = "DATA_NOT_LINKED_TO_YOU"
USED_TO_TRACK_YOU = "DATA_USED_TO_TRACK_YOU"
NOT_COLLECTED = "DATA_NOT_COLLECTED"

# Names must have a token, or the push would silently drop a declared data type.
assert set(CATEGORY_IDS) == set(DATA_TYPE_NAMES), "CATEGORY_IDS out of sync with DATA_TYPE_NAMES"
assert set(PURPOSE_IDS) == set(PURPOSE_NAMES), "PURPOSE_IDS out of sync with PURPOSE_NAMES"


# The house App Privacy label, merged into EVERY deployment by plan.to_deploy_plan
# (with_standard below) — it is deliberately not an input field, because every
# shipped app embeds the same ad SDK regardless of what the app itself does:
#   Device ID          — Analytics + Third-Party Advertising, not linked, used for tracking
#   Advertising Data   — Analytics + Third-Party Advertising, linked to identity, used for tracking
#   Performance Data   — Third-Party Advertising + Analytics, not linked, not used for tracking
# which renders in App Store Connect as: Identifiers (Device ID, tracking),
# Usage Data (Advertising Data, tracking), Diagnostics (Performance Data).
# Same camelCase shape Agent-2 emits and usage_records() expands.
STANDARD_PRIVACY_USAGES: list[dict] = [
    {"dataType": "Device ID", "linkedToIdentity": False, "usedForTracking": True,
     "purposes": ["Analytics", "Third-Party Advertising"]},
    {"dataType": "Advertising Data", "linkedToIdentity": True, "usedForTracking": True,
     "purposes": ["Analytics", "Third-Party Advertising"]},
    {"dataType": "Performance Data", "linkedToIdentity": False, "usedForTracking": False,
     "purposes": ["Third-Party Advertising", "Analytics"]},
]


def with_standard(usages: list[dict] | None) -> list[dict]:
    """Union the standard label with an app's own declared usages, one entry per
    data type. Purposes union; linkedToIdentity/usedForTracking OR — a disclosed
    use is never dropped and never weakened, so the result is at least as strong
    as both inputs. `usages` may be [] or None (app adds nothing): the result is
    then exactly the standard label — the floor every deployment publishes."""
    merged: dict[str, dict] = {}
    for u in [*STANDARD_PRIVACY_USAGES, *(usages or [])]:
        cur = merged.setdefault(u["dataType"], {
            "dataType": u["dataType"], "linkedToIdentity": False,
            "usedForTracking": False, "purposes": []})
        cur["linkedToIdentity"] = cur["linkedToIdentity"] or bool(u["linkedToIdentity"])
        cur["usedForTracking"] = cur["usedForTracking"] or bool(u["usedForTracking"])
        cur["purposes"] += [p for p in u.get("purposes", []) if p not in cur["purposes"]]
    return list(merged.values())


def usage_records(usages: list[dict]) -> list[tuple[str | None, str | None, str | None]]:
    """Expand Agent-2/input data usages into the (category_id, purpose_id,
    protection_id) triples to POST as appDataUsages — one record per
    (purpose x dataProtection) per data type, exactly like fastlane's
    upload_app_privacy_details_to_app_store.

    protections = [linked|not-linked] plus DATA_USED_TO_TRACK_YOU when tracking.
    Empty `usages` (app collects nothing) yields a single not-collected record.
    """
    if not usages:
        return [(None, None, NOT_COLLECTED)]
    out: list[tuple[str | None, str | None, str | None]] = []
    for u in usages:
        category_id = CATEGORY_IDS[u["dataType"]]
        protections = [LINKED_TO_YOU if u["linkedToIdentity"] else NOT_LINKED_TO_YOU]
        if u["usedForTracking"]:
            protections.append(USED_TO_TRACK_YOU)
        purpose_ids = [PURPOSE_IDS[p] for p in u.get("purposes", [])] or [None]
        for purpose_id in purpose_ids:
            for protection_id in protections:
                out.append((category_id, purpose_id, protection_id))
    return out


def validate_data_usages(field: str, usages) -> list[Finding]:
    if not isinstance(usages, list):
        return [Finding(field, "not_list", "dataTypes must be a list")]
    findings: list[Finding] = []
    for i, u in enumerate(usages):
        at = f"{field}[{i}]"
        if not isinstance(u, dict):
            findings.append(Finding(at, "not_object", "entry must be an object"))
            continue
        if u.get("dataType") not in DATA_TYPE_NAMES:
            findings.append(Finding(at, "bad_data_type", f"{u.get('dataType')!r} is not an Apple data type"))
        if not isinstance(u.get("linkedToIdentity"), bool):
            findings.append(Finding(at, "not_bool", "linkedToIdentity must be a boolean"))
        if not isinstance(u.get("usedForTracking"), bool):
            findings.append(Finding(at, "not_bool", "usedForTracking must be a boolean"))
        purposes = u.get("purposes")
        if not isinstance(purposes, list) or not purposes:
            findings.append(Finding(at, "missing_purposes", "purposes must be a non-empty list"))
        else:
            for p in purposes:
                if p not in PURPOSE_NAMES:
                    findings.append(Finding(at, "bad_purpose", f"{p!r} is not an Apple purpose"))
    return findings


# The standard label is injected without going through the input schema's
# per-entry validators, so prove at import time it is push-valid.
assert not validate_data_usages("STANDARD_PRIVACY_USAGES", STANDARD_PRIVACY_USAGES), \
    "STANDARD_PRIVACY_USAGES is not a valid App Privacy declaration"
