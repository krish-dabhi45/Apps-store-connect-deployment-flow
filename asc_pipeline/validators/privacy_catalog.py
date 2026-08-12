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
