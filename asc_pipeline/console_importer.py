"""ASC console document -> PipelineInput.

The upstream input is shaped like the App Store Connect web console: sections
(app_level_info, version_level_info, app_review_information, app_privacy,
pricing_and_availability, build_and_compliance, app_store_description), each a
list of {"field": <console label>, "value"/"example_value": <value>}.

This module converts that document into the pipeline's typed contract and
returns a per-field coverage report. Nothing is silently dropped: every field
in the document lands in exactly one bucket —

  mapped        carried into PipelineInput (detail says where)
  defaulted     absent from the document; the contract default applies
  ignored       present but deliberately not carried (detail says why —
                account-level in ASC, Apple's own default, or informational)
  unsupported   the pipeline lacks the capability (detail names the missing
                piece: media upload endpoints, build linking, Iris-only fields)

Anything required that cannot be recovered raises ConsoleImportError listing
every problem at once.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .halt import ConsoleImportError
from .input_validator import validate_input
from .raw_input import PipelineInput

# Top-level section keys unique to an ASC-console-shaped document. Their presence
# is what distinguishes it from the raw PipelineInput format (whose top-level
# keys are app/concept/legal/urls/...). Overlap between the two is impossible,
# so any one of these is a reliable discriminator.
_CONSOLE_SECTION_KEYS = frozenset({
    "app_level_info", "version_level_info", "app_review_information", "app_privacy",
    "pricing_and_availability", "build_and_compliance", "app_store_description",
})


def is_console_document(doc: dict) -> bool:
    """True if `doc` is an ASC-console-shaped document rather than raw PipelineInput."""
    return isinstance(doc, dict) and bool(_CONSOLE_SECTION_KEYS & doc.keys())

# Console country names -> Apple territory IDs (ISO 3166-1 alpha-3). Extend as
# needed; an unknown name is a blocking error, never a guess.
_COUNTRY_ALPHA3 = {
    "united states": "USA", "india": "IND", "united kingdom": "GBR",
    "germany": "DEU", "france": "FRA", "canada": "CAN", "australia": "AUS",
    "japan": "JPN", "brazil": "BRA", "mexico": "MEX", "spain": "ESP",
    "italy": "ITA", "netherlands": "NLD", "sweden": "SWE", "ireland": "IRL",
    "new zealand": "NZL", "switzerland": "CHE", "austria": "AUT",
    "singapore": "SGP", "south korea": "KOR", "china mainland": "CHN",
}

_PRICE_AMOUNT = re.compile(r"\$(\d+\.\d{2})")


@dataclass(frozen=True)
class Coverage:
    section: str
    field: str
    status: str  # mapped | defaulted | ignored | unsupported
    detail: str


def _norm_label(label: str) -> str:
    """Canonical form of a console field label for matching.

    App Store Connect renders labels with a typographic apostrophe — "What's
    New" is U+2019, not U+0027 — so a document copied or exported from the
    console carries the curly form while our lookups are written with a straight
    quote. Folding both apostrophe styles (plus case and whitespace) here is what
    keeps `take("version_level_info", "What's New")` matching a real console
    label instead of silently missing it and emptying whatsNew. Both the key
    build and the lookup route through this, so they always agree.
    """
    return " ".join(str(label).replace("’", "'").split()).lower()


def _flatten(doc: dict) -> dict[tuple[str, str], object]:
    """{(section, normalized-field-label): value}. Accepts sections that are a
    {"fields": [...]} list or a bare {"field": ..., "value": ...} object, and
    both "value" and "example_value" as the value key."""
    out: dict[tuple[str, str], object] = {}
    for section, body in doc.items():
        if not isinstance(body, dict):
            continue
        entries = body.get("fields") if isinstance(body.get("fields"), list) else \
            ([body] if "field" in body else [])
        for f in entries:
            if isinstance(f, dict) and "field" in f:
                out[(section, _norm_label(f["field"]))] = \
                    f.get("value", f.get("example_value"))
    return out


def _category_id(name: str) -> str:
    """Console display name -> appCategories id: 'Photo & Video' -> PHOTO_AND_VIDEO."""
    return re.sub(r"\s+", "_", name.strip().replace("&", "AND").upper())


def import_console_document(doc: dict) -> tuple[PipelineInput, list[Coverage]]:
    fields = _flatten(doc)
    problems: list[str] = []
    report: list[Coverage] = []
    consumed: set[tuple[str, str]] = set()

    def take(section: str, label: str):
        key = (section, _norm_label(label))
        consumed.add(key)
        return fields.get(key)

    def mapped(section, label, detail):
        report.append(Coverage(section, label, "mapped", detail))

    def require(section, label, value, what):
        if value in (None, ""):
            problems.append(f"{section}.{label}: required — {what}")
        return value

    # ---- app_level_info ---------------------------------------------------
    bundle_id = require("app_level_info", "Bundle ID",
                        take("app_level_info", "Bundle ID"), "app.bundle_id")
    sku = require("app_level_info", "SKU", take("app_level_info", "SKU"), "app.sku")
    if bundle_id:
        mapped("app_level_info", "Bundle ID", "app.bundle_id (passthrough)")
    if sku:
        mapped("app_level_info", "SKU", "app.sku (passthrough)")

    # App Name and User Access are only consulted when the app record must be
    # CREATED (it does not yet exist). Both are optional here: an existing-app
    # document simply omits them and they default.
    app_name = take("app_level_info", "App Name")
    if app_name:
        mapped("app_level_info", "App Name",
               "app.name (provisional name used only to create a new app record; "
               "the generated store name is reconciled during deploy)")
    else:
        report.append(Coverage("app_level_info", "App Name", "defaulted",
                               "absent; required only when creating a new app record"))

    access_raw = take("app_level_info", "User Access")
    user_access = None
    if isinstance(access_raw, str) and access_raw.strip():
        a = access_raw.strip().lower()
        user_access = "FULL" if a.startswith("full") else \
            "LIMITED" if a.startswith("limited") else None
        if user_access:
            mapped("app_level_info", "User Access",
                   f"app.user_access = {user_access} (recorded only; Apple sets team "
                   "user access via a separate roles step, not at app creation)")
        else:
            problems.append(f"app_level_info.User Access: cannot map {access_raw!r} — "
                            "expected 'Full Access' or 'Limited Access'")
    else:
        report.append(Coverage("app_level_info", "User Access", "defaulted",
                               "absent; team user-access left unset"))

    category_name = take("app_level_info", "Primary Category")
    primary_category = None
    if category_name:
        primary_category = _category_id(str(category_name))
        mapped("app_level_info", "Primary Category",
               f"app.primary_category = {primary_category} (appCategories id; "
               "validated live by Apple, not offline)")
    else:
        problems.append(
            "app_level_info.Primary Category: required — the console has it under "
            "App Information; add {\"field\": \"Primary Category\", \"value\": \"Productivity\"}")

    rights_raw = take("app_level_info", "Content Rights")
    content_rights = None
    if isinstance(rights_raw, str) and rights_raw.strip().lower().startswith("no"):
        content_rights = "DOES_NOT_USE_THIRD_PARTY_CONTENT"
    elif isinstance(rights_raw, str) and rights_raw.strip().lower().startswith("yes"):
        content_rights = "USES_THIRD_PARTY_CONTENT"
    else:
        problems.append(f"app_level_info.Content Rights: cannot map {rights_raw!r} — "
                        "expected an answer starting Yes/No")
    if content_rights:
        mapped("app_level_info", "Content Rights",
               f"legal.content_rights_declaration = {content_rights}")

    dsa = take("app_level_info", "Digital Services Act (DSA) Status")
    dsa_confirmed = False
    if isinstance(dsa, dict):
        status = str(dsa.get("trader_status", "")).lower()
        dsa_confirmed = "trader" in status and "not a trader" not in status
        mapped("app_level_info", "Digital Services Act (DSA) Status",
               f"legal.dsa_trader_status_confirmed = {dsa_confirmed} (from trader_status)")
        report.append(Coverage(
            "app_level_info", "DSA contact / entity / labels URL", "ignored",
            "account-level in App Store Connect (Business section), not a per-app "
            "API attribute — set once on the developer account"))
    else:
        problems.append("app_level_info.Digital Services Act (DSA) Status: required object "
                        "with trader_status")

    # Privacy policy URL appears in both app_level_info and app_privacy; either
    # works. Consume both keys up front — `or` short-circuits, and an unconsumed
    # key would be misreported as an unrecognized field.
    policy_app_level = take("app_level_info", "Privacy Policy URL")
    policy_url = take("app_privacy", "Privacy Policy URL") or policy_app_level
    if policy_url:
        mapped("app_privacy", "Privacy Policy URL",
               "urls.privacy_policy_url -> appInfoLocalizations.privacyPolicyUrl")
    choices_url = take("app_privacy", "Privacy Choices URL") or ""
    if choices_url:
        mapped("app_privacy", "Privacy Choices URL",
               "urls.privacy_choices_url -> appInfoLocalizations.privacyChoicesUrl")

    # ---- version_level_info -----------------------------------------------
    screenshots = take("version_level_info", "Screenshots")
    locale = "en-US"
    if isinstance(screenshots, list) and screenshots:
        locales = {s.get("locale") for s in screenshots if isinstance(s, dict) and s.get("locale")}
        if len(locales) == 1:
            locale = locales.pop()
        report.append(Coverage(
            "version_level_info", "Screenshots", "unsupported",
            f"media upload needs the appScreenshotSets/appScreenshots reserve-and-upload "
            f"endpoints, which AscClient does not implement; locale {locale!r} was taken "
            "from the screenshot entries for app.primary_locale"))
    else:
        report.append(Coverage("version_level_info", "Screenshots", "defaulted",
                               "none in document; primary_locale defaults to en-US"))
    if take("version_level_info", "App Preview") is not None:
        report.append(Coverage(
            "version_level_info", "App Preview", "unsupported",
            "video upload needs the appPreviewSets/appPreviews reserve-and-upload "
            "endpoints, which AscClient does not implement"))

    support_url = take("version_level_info", "Support URL") or ""
    marketing_url = take("version_level_info", "Marketing URL") or ""
    if support_url:
        mapped("version_level_info", "Support URL",
               "urls.support_url -> appStoreVersionLocalizations.supportUrl")
    if marketing_url:
        mapped("version_level_info", "Marketing URL",
               "urls.marketing_url -> appStoreVersionLocalizations.marketingUrl")

    copyright_raw = require("version_level_info", "Copyright",
                            take("version_level_info", "Copyright"), "app.copyright")
    if copyright_raw:
        mapped("version_level_info", "Copyright",
               "app.copyright (Field Normalizer reformats to '(c) <year> <entity>. "
               "All rights reserved.')")

    # ---- app_review_information -------------------------------------------
    contact = take("app_review_information", "Contact Information") or {}
    if contact:
        mapped("app_review_information", "Contact Information",
               "review.contact_* (pushed to appStoreReviewDetails during deploy; "
               "Apple requires all four contact fields, phone in +<countrycode> form)")
    signin = take("app_review_information", "Sign-In Information") or {}
    if signin:
        mapped("app_review_information", "Sign-In Information",
               "review.demo_account_* (pushed to appStoreReviewDetails during deploy)")
    if take("app_review_information", "Notes") is not None:
        report.append(Coverage(
            "app_review_information", "Notes", "unsupported",
            "the pipeline's reviewNotes is authored by Agent-1 from the concept; "
            "there is no field for verbatim human-authored review notes yet"))

    # ---- app_privacy ------------------------------------------------------
    data_types = take("app_privacy", "Data Types") or []
    collected = []
    for it in data_types:
        purposes = it.get("purpose", [])
        collected.append({
            "data": it["data_type"],
            "purpose": ", ".join(purposes) if isinstance(purposes, list) else str(purposes),
            "linked_to_user": bool(it.get("linked_to_you", False)),
            "used_for_tracking": bool(it.get("used_for_tracking", False)),
        })
    if data_types:
        mapped("app_privacy", "Data Types",
               f"privacy.collected ({len(collected)} entries; names are already Apple "
               "taxonomy, Agent-2 maps them 1:1)")

    # ---- pricing_and_availability -----------------------------------------
    avail_raw = take("pricing_and_availability", "App Availability") or {}
    all_territories = False
    if isinstance(avail_raw, dict):
        option = str(avail_raw.get("availability_option", "")).lower()
        all_territories = option.startswith("all countries")
        if avail_raw.get("publish_as_pre_order"):
            problems.append("pricing_and_availability.App Availability: "
                            "publish_as_pre_order=true is not supported — pre-order "
                            "creation is not implemented")
        if all_territories:
            mapped("pricing_and_availability", "App Availability",
                   'availability.all_territories = true -> territories "ALL" '
                   "(availableInNewTerritories=true)")
        else:
            problems.append("pricing_and_availability.App Availability: only the "
                            "'All Countries or Regions' option is mapped; for a subset, "
                            "supply availability.territories as alpha-3 codes")

    price_raw = take("pricing_and_availability", "Price") or {}
    price = None
    if isinstance(price_raw, dict) and price_raw.get("price_schedule"):
        sched = price_raw["price_schedule"]
        m = _PRICE_AMOUNT.search(str(sched.get("selected_price_point", "")))
        country = str(sched.get("base_country_or_region", "")).strip().lower()
        terr = _COUNTRY_ALPHA3.get(country)
        if not m:
            problems.append(f"pricing_and_availability.Price: no $ amount in "
                            f"{sched.get('selected_price_point')!r}")
        elif not terr:
            problems.append(f"pricing_and_availability.Price: unknown base country "
                            f"{sched.get('base_country_or_region')!r} — add it to "
                            "_COUNTRY_ALPHA3")
        else:
            price = {"base_territory": terr, "amount": m.group(1), "currency": "USD"}
            mapped("pricing_and_availability", "Price",
                   f"price = {m.group(1)} USD base {terr} (matched to Apple's price "
                   "point by exact customerPrice)")
            if sched.get("start_date"):
                report.append(Coverage(
                    "pricing_and_availability", "Price.start_date", "ignored",
                    "the schedule is created effective immediately; a future start "
                    "date is not passed through"))
    if take("pricing_and_availability", "Tax Category") is not None:
        report.append(Coverage(
            "pricing_and_availability", "Tax Category", "unsupported",
            "not settable via the public ASC API (console/Iris only); 'App Store "
            "software' is Apple's default so no action is needed for it"))

    # ---- build_and_compliance ---------------------------------------------
    build = take("build_and_compliance", "Signed Build") or {}
    version_string = require("build_and_compliance", "Signed Build",
                             build.get("version") if isinstance(build, dict) else None,
                             "version field inside Signed Build -> app.version_string")
    if version_string:
        mapped("build_and_compliance", "Signed Build",
               f"version {version_string} -> app.version_string; the binary itself "
               "(build_number, signing, profile) is uploaded via Xcode/Transporter and "
               "version-build linking is not implemented")

    export = take("build_and_compliance", "Export Compliance") or {}
    uses_encryption = bool(export.get("uses_encryption", False))
    exempt = bool(export.get("exempt", False))
    non_exempt = uses_encryption and not exempt
    if export:
        mapped("build_and_compliance", "Export Compliance",
               f"legal.uses_non_exempt_encryption = {non_exempt} "
               "(uses_encryption AND NOT exempt)")

    # ---- version What's New (changelog -> whatsNew) -----------------------
    whats_new = take("version_level_info", "What's New")
    changelog: list[str] = []
    if isinstance(whats_new, list):
        changelog = [str(x).strip() for x in whats_new if str(x).strip()]
    elif isinstance(whats_new, str) and whats_new.strip():
        changelog = [ln.strip("-* ").strip() for ln in whats_new.splitlines() if ln.strip()]
    if changelog:
        mapped("version_level_info", "What's New",
               "concept.changelog — Agent-1 writes whatsNew from exactly these items")

    # ---- in-app purchases (monetization -> description disclosure) --------
    iap = take("pricing_and_availability", "In-App Purchases") or {}
    monetization = {"subscription_plans": [], "one_time_purchases": [],
                    "terms_url": "", "privacy_url": ""}
    if isinstance(iap, dict) and iap:
        monetization = {
            "subscription_plans": list(iap.get("subscriptions", []) or []),
            "one_time_purchases": list(iap.get("one_time", []) or []),
            "terms_url": str(iap.get("terms_url", "") or ""),
            "privacy_url": str(iap.get("privacy_url", "") or ""),
        }
        mapped("pricing_and_availability", "In-App Purchases",
               "monetization — an exact subscription disclosure is appended to the description")

    # ---- app_store_description --------------------------------------------
    description = require("app_store_description", "Description",
                          take("app_store_description", "Description"), "concept.pitch")
    if description:
        mapped("app_store_description", "Description",
               "concept.pitch — Agent-1 GENERATES the listing copy grounded in this "
               "text and the character limits; it is not passed through verbatim")

    # Anything in the document we did not explicitly handle is surfaced, not dropped.
    for (section, label), _ in fields.items():
        if (section, label) not in consumed:
            report.append(Coverage(section, label, "ignored",
                                   "unrecognized console field — not mapped"))

    if problems:
        raise ConsoleImportError(problems)

    pipeline_input = {
        "app": {
            "bundle_id": bundle_id, "sku": sku, "primary_category": primary_category,
            "version_string": version_string, "copyright": copyright_raw,
            "primary_locale": locale, "platform": "IOS",
            "name": app_name or "", "user_access": user_access,
        },
        "concept": {"pitch": description, "changelog": changelog},
        "legal": {
            "uses_non_exempt_encryption": non_exempt,
            "content_rights_declaration": content_rights,
            "dsa_trader_status_confirmed": dsa_confirmed,
        },
        "urls": {
            "marketing_url": marketing_url, "support_url": support_url,
            "privacy_policy_url": policy_url or "", "privacy_choices_url": choices_url,
        },
        "privacy": {"collects_data": bool(collected), "collected": collected},
        "review": {
            "contact_first_name": contact.get("first_name", ""),
            "contact_last_name": contact.get("last_name", ""),
            "contact_email": contact.get("email", ""),
            "contact_phone": contact.get("phone_number", ""),
            "demo_account_required": bool(signin.get("sign_in_required", False)),
            "demo_account_name": signin.get("username", ""),
            "demo_account_password": signin.get("password", ""),
        },
        "availability": {"all_territories": all_territories, "territories": []},
        "price": price,
        "monetization": monetization,
    }
    return validate_input(pipeline_input), report


def load_input(path: str | Path) -> tuple[PipelineInput, list[Coverage]]:
    """Load an input file in either supported format and return a validated
    PipelineInput plus a coverage report. A console-shaped document is imported
    (report describes each field's fate); a raw PipelineInput document is
    validated directly (empty report — nothing was mapped/dropped)."""
    doc = json.loads(Path(path).read_text())
    if is_console_document(doc):
        return import_console_document(doc)
    return validate_input(doc), []
