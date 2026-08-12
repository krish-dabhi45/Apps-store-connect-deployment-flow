"""Deploy shaping — splits a Submission into the three ASC resources the API
writes to, so each maps to a reconcile call:

  AppInfoLocalization        name, subtitle, privacyPolicyUrl, privacyChoicesUrl
  AppStoreVersionLocalization description, keywords, promotionalText, whatsNew,
                             marketingUrl, supportUrl
  AppStoreVersion            versionString, copyright

bundle_id and SKU are carried through untouched. Returns a plain dict so it can be
stored as-is in the durable job payload (JSON).
"""

from __future__ import annotations

_VERSION_LOCALIZATION_FIELDS = (
    "description", "keywords", "promotionalText", "whatsNew", "marketingUrl", "supportUrl",
)


def to_deploy_plan(
    submission: dict,
    *,
    primary_category: str,
    content_rights: str,
    uses_non_exempt_encryption: bool,
    manual_submit: bool,
    skip_session: bool,
    platform: str = "IOS",
) -> dict:
    app_info_localizations: dict[str, dict] = {}
    version_localizations: dict[str, dict] = {}
    for listing in submission["listings"]:
        loc = listing["locale"]
        app_info_localizations[loc] = {
            "name": listing["name"],
            "subtitle": listing.get("subtitle", ""),
        }
        # Spec-verified appInfoLocalizations attributes. Included only when set:
        # reconcile treats "" and absent-on-Apple as equal, but a desired "" vs a
        # URL already live in ASC would diff — and clear it. Omitting empties
        # makes a blank input a no-op instead of a deletion.
        for src, dst in (("privacyPolicyUrl", "privacyPolicyUrl"),
                         ("privacyChoicesUrl", "privacyChoicesUrl")):
            if listing.get(src):
                app_info_localizations[loc][dst] = listing[src]
        version_localizations[loc] = {
            k: listing.get(k, "") for k in _VERSION_LOCALIZATION_FIELDS
        }
    return {
        "bundle_id": submission["bundle_id"],
        "sku": submission["sku"],
        "platform": platform,
        "primary_category": primary_category,
        "content_rights_declaration": content_rights,
        "uses_non_exempt_encryption": uses_non_exempt_encryption,
        "version": {
            "versionString": submission["versionString"],
            "copyright": submission["copyright"],
        },
        "app_info_localizations": app_info_localizations,
        "version_localizations": version_localizations,
        "review_notes": submission.get("reviewNotes", ""),
        "age_rating": submission.get("ageRating", {}),
        # Agent-2 output — mapped to Iris tokens and pushed in the session phase.
        "privacy_usages": submission.get("privacyUsages", []),
        # Agent-3 output.
        "release_type": submission.get("releaseType", "MANUAL"),
        "scheduled_release_date": submission.get("scheduledReleaseDate"),
        "territories": submission.get("territories"),
        "price_point": submission.get("pricePoint"),
        "manual_submit": manual_submit,
        "skip_session": skip_session,
    }
