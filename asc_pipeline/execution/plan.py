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

from ..validators.privacy_catalog import with_standard

_VERSION_LOCALIZATION_FIELDS = (
    "description", "keywords", "promotionalText", "whatsNew", "marketingUrl", "supportUrl",
)


def _review_details(review: dict, notes: str) -> dict:
    """appStoreReviewDetails attributes from the input's review section. Empty
    fields are omitted so a blank input never clears a value already in ASC."""
    attrs = {dst: review[src] for src, dst in (
        ("contact_first_name", "contactFirstName"),
        ("contact_last_name", "contactLastName"),
        ("contact_email", "contactEmail"),
        ("contact_phone", "contactPhone"),
    ) if review.get(src)}
    if notes:
        attrs["notes"] = notes
    # Always explicit so flipping demo_account_required back to false clears a
    # stale true on Apple's side via reconcile.
    attrs["demoAccountRequired"] = bool(review.get("demo_account_required"))
    if attrs["demoAccountRequired"]:
        for src, dst in (("demo_account_name", "demoAccountName"),
                         ("demo_account_password", "demoAccountPassword")):
            if review.get(src):
                attrs[dst] = review[src]
    return attrs

def to_deploy_plan(
    submission: dict,
    *,
    primary_category: str,
    content_rights: str,
    uses_non_exempt_encryption: bool,
    manual_submit: bool,
    skip_session: bool,
    platform: str = "IOS",
    products: dict | None = None,
    media: dict | None = None,
    review: dict | None = None,
    privacy_data_types: list | None = None,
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
        # Nothing fills this any more: the listing carries one name. push_api's
        # ladder reads the key and ends at the live reserved brand, which Apple
        # already accepted as unique, so a 409 on the manufactured name still
        # ships. Kept explicit so the plan shape is unchanged for resumed jobs.
        "app_name_fallbacks": {},
        "version_localizations": version_localizations,
        "review_notes": submission.get("reviewNotes", ""),
        # Input's review contact + demo account + the manufactured notes, shaped
        # as appStoreReviewDetails attributes (pushed in push_api.version_branch).
        "review_details": _review_details(review or {}, submission.get("reviewNotes", "")),
        "age_rating": submission.get("ageRating", {}),
        # App Privacy pushed in the session phase. Deterministic input `data_types`
        # (already Apple-shaped) win over Agent-3's mapping of `collected` — privacy
        # is legally load-bearing, so an explicit declaration is authoritative.
        # Either way the fleet-standard ad-SDK label (STANDARD_PRIVACY_USAGES) is
        # unioned in: every deployment publishes it, input only ever ADDS the
        # app's own functional collection on top. Not overridable from input —
        # deploy.skip_session is the only way to leave App Privacy untouched.
        "privacy_usages": with_standard(
            privacy_data_types or submission.get("privacyUsages", [])),
        # Field Normalizer output.
        "release_type": submission.get("releaseType", "MANUAL"),
        "scheduled_release_date": submission.get("scheduledReleaseDate"),
        "territories": submission.get("territories"),
        "price_point": submission.get("pricePoint"),
        # IAP + subscription products — input passthrough (not manufactured).
        "products": products or {},
        # Screenshots to upload — input passthrough.
        "media": media or {},
        "manual_submit": manual_submit,
        "skip_session": skip_session,
    }
