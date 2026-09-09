"""Apple App Privacy taxonomy — the developer-facing data-type and purpose NAMES.

Agent-3 emits Apple's published names (e.g. "Email Address", "App Functionality")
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


# The house App Privacy label — the ENTIRE label every deployment publishes
# (plan.to_deploy_plan copies it verbatim into every plan). Deliberately not an
# input field and nothing is unioned on top: every shipped app embeds the same ad
# SDK, and per-app additions are what made the published label drift.
#   Device ID          — Analytics + Third-Party Advertising, not linked, used for tracking
#   Advertising Data   — Analytics + Third-Party Advertising, not linked, used for tracking
#   Performance Data   — Third-Party Advertising + Analytics, not linked, not used for tracking
# which renders in App Store Connect as: Identifiers (Device ID, tracking),
# Usage Data (Advertising Data, tracking), Diagnostics (Performance Data).
# Same camelCase shape Agent-3 emits and usage_records() expands.
STANDARD_PRIVACY_USAGES: list[dict] = [
    {"dataType": "Device ID", "linkedToIdentity": False, "usedForTracking": True,
     "purposes": ["Analytics", "Third-Party Advertising"]},
    {"dataType": "Advertising Data", "linkedToIdentity": False, "usedForTracking": True,
     "purposes": ["Analytics", "Third-Party Advertising"]},
    {"dataType": "Performance Data", "linkedToIdentity": False, "usedForTracking": False,
     "purposes": ["Third-Party Advertising", "Analytics"]},
]


def usage_records(usages: list[dict]) -> list[tuple[str | None, str | None, str | None]]:
    """Expand Agent-3/input data usages into the (category_id, purpose_id,
    protection_id) triples to POST as appDataUsages: one record per purpose for
    the linked/not-linked protection, plus ONE purpose-less record per data type
    when it is used for tracking.

    The tracking record carries no purpose because Apple does not store one.
    Verified live against an app's own appDataUsages: rows POSTed as
    (DEVICE_ID, ANALYTICS, DATA_USED_TO_TRACK_YOU) and
    (DEVICE_ID, THIRD_PARTY_ADVERTISING, DATA_USED_TO_TRACK_YOU) both read back as
    (DEVICE_ID, None, DATA_USED_TO_TRACK_YOU), in the same response where every
    non-tracking row DID return its purpose — "used to track you" is a per-data-type
    flag in Apple's model, not a per-purpose one. Crossing purposes into it (which
    is what fastlane's expansion does) made the Iris reconcile diff every tracking
    record as foreign on every run: it deleted four rows and re-created four rows
    on each deploy, republishing the same label and leaving it briefly incomplete
    in between.

    Empty `usages` (app collects nothing) yields a single not-collected record.
    """
    if not usages:
        return [(None, None, NOT_COLLECTED)]
    out: list[tuple[str | None, str | None, str | None]] = []
    for u in usages:
        category_id = CATEGORY_IDS[u["dataType"]]
        protection_id = LINKED_TO_YOU if u["linkedToIdentity"] else NOT_LINKED_TO_YOU
        for purpose_id in ([PURPOSE_IDS[p] for p in u.get("purposes", [])] or [None]):
            out.append((category_id, purpose_id, protection_id))
        if u["usedForTracking"]:
            out.append((category_id, None, USED_TO_TRACK_YOU))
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
