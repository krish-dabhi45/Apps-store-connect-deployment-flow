"""Offline tests: console-document import (asc_pipeline/importer.py).

Grounded in examples/console/dailyplanner-console.json, a real ASC-console-shaped
export (app_level_info/version_level_info/app_review_information/app_privacy/
pricing_and_availability/build_and_compliance/app_store_description sections).
Every assertion below was checked against the actual import_console_document()
output, not assumed.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.console_importer import (
    import_console_document,
    is_console_document,
    load_input,
)
from asc_pipeline.halt import ConsoleImportError

CONSOLE_PATH = Path(__file__).resolve().parents[1] / "examples" / "console" / "dailyplanner-console.json"
CONSOLE_DOC = json.loads(CONSOLE_PATH.read_text())


def test_dailyplanner_console_imports_exact_field_values():
    pi, _report = import_console_document(CONSOLE_DOC)

    assert pi.app.bundle_id == "com.acmeapps.dailyplanner"
    assert pi.app.sku == "com.acmeapps.dailyplanner"  # sku is forced equal to bundle_id
    assert pi.app.primary_category == "PRODUCTIVITY"  # "Productivity" -> _category_id()
    assert pi.app.version_string == "3.2.0"  # from Signed Build.version, not app_level_info
    assert pi.app.copyright == "© 2026 Acme Apps Pvt. Ltd. All rights reserved."
    assert pi.app.primary_locale == "en-US"  # taken from the Screenshots entries' locale

    assert pi.legal.content_rights_declaration == "DOES_NOT_USE_THIRD_PARTY_CONTENT"
    assert pi.legal.dsa_trader_status_confirmed is True  # "This is a trader account"
    assert pi.legal.uses_non_exempt_encryption is False  # uses_encryption=True AND exempt=True

    assert pi.urls.privacy_policy_url == "https://acmeapps.com/dailyplanner/privacy-policy"
    assert pi.urls.privacy_choices_url == "https://acmeapps.com/dailyplanner/privacy-choices"
    assert pi.urls.support_url == "https://acmeapps.com/dailyplanner/support"
    assert pi.urls.marketing_url == "https://acmeapps.com/dailyplanner"

    assert pi.privacy.collects_data is True
    assert len(pi.privacy.collected) == 4
    email = pi.privacy.collected[0]
    assert email.data == "Email Address" and email.purpose == "App Functionality"
    assert email.linked_to_user is True and email.used_for_tracking is False
    tracking_flags = {item.data: item.used_for_tracking for item in pi.privacy.collected}
    assert tracking_flags == {
        "Email Address": False, "User ID": False,
        "Product Interaction": False, "Crash Data": False,
    }

    assert pi.review.contact_first_name == "Priya"
    assert pi.review.contact_last_name == "Sharma"
    assert pi.review.contact_email == "priya.sharma@acmeapps.com"
    assert pi.review.demo_account_required is True
    assert pi.review.demo_account_name == "appreview_demo"
    assert pi.review.demo_account_password == "R3v1ewDemo!2026"

    assert pi.availability.all_territories is True
    assert pi.availability.territories == []

    assert pi.price is not None
    assert pi.price.base_territory == "USA"
    assert pi.price.amount == "0.00"  # matched from "Free ($0.00)" by _PRICE_AMOUNT regex

    # concept.pitch comes from app_store_description, whose section is a bare
    # {"field": ..., "example_value": ...} object rather than a {"fields": [...]}
    # list — a different shape from every other section. Confirms _flatten()'s
    # fallback branch actually gets exercised by real input, not just in theory.
    assert pi.concept.pitch.startswith("DailyPlanner is a task and calendar app")
    assert "Requires iOS 16 or later." in pi.concept.pitch


def test_dailyplanner_coverage_buckets_are_correct():
    """Every field in the document must land in exactly one bucket, and the
    unsupported/ignored buckets must be the ones the importer's docstring
    promises — not a silently dropped field miscounted as handled."""
    _pi, report = import_console_document(CONSOLE_DOC)

    by_field = {(c.section, c.field): c.status for c in report}

    unsupported = {
        ("version_level_info", "Screenshots"),
        ("version_level_info", "App Preview"),
        ("app_review_information", "Notes"),
        ("pricing_and_availability", "Tax Category"),
    }
    ignored = {
        ("app_level_info", "DSA contact / entity / labels URL"),
        ("pricing_and_availability", "Price.start_date"),
    }
    for key in unsupported:
        assert by_field[key] == "unsupported", key
    for key in ignored:
        assert by_field[key] == "ignored", key

    # No field fell through to the catch-all "unrecognized console field" bucket
    # — every field in this real document is explicitly handled, one way or another.
    unrecognized = [c for c in report if c.detail == "unrecognized console field — not mapped"]
    assert unrecognized == [], unrecognized

    # Signed Build carries build_number/signing/profile beyond the version string;
    # those are covered by the "mapped" Signed Build entry's own detail, not a
    # separate bucket — confirm that detail actually says so instead of staying silent.
    signed_build_detail = next(c.detail for c in report if c.field == "Signed Build")
    assert "build_number, signing, profile" in signed_build_detail


def test_missing_primary_category_blocks_with_exact_message():
    """Primary Category drives real App Store category placement — Apple always
    requires it in App Information, so the importer must hard-block rather than
    invent a default. Verified against the actual raised error, not assumed."""
    doc = json.loads(CONSOLE_PATH.read_text())
    fields = doc["app_level_info"]["fields"]
    doc["app_level_info"]["fields"] = [f for f in fields if f["field"] != "Primary Category"]

    try:
        import_console_document(doc)
        assert False, "missing Primary Category must raise ConsoleImportError"
    except ConsoleImportError as e:
        assert any("Primary Category" in p and "required" in p for p in e.problems)


def test_missing_dsa_status_blocks():
    doc = json.loads(CONSOLE_PATH.read_text())
    fields = doc["app_level_info"]["fields"]
    doc["app_level_info"]["fields"] = [
        f for f in fields if f["field"] != "Digital Services Act (DSA) Status"
    ]

    try:
        import_console_document(doc)
        assert False, "missing DSA Status must raise ConsoleImportError"
    except ConsoleImportError as e:
        assert any("Digital Services Act (DSA) Status" in p for p in e.problems)


def test_load_input_autodetects_console_vs_raw():
    """load_input routes by format: a console document is imported (non-empty
    coverage report); a raw PipelineInput document is validated directly (empty
    report). run_pipeline relies on this to accept either file shape."""
    examples = Path(__file__).resolve().parents[1] / "examples"

    console_doc = json.loads((examples / "console" / "dailyplanner-console.json").read_text())
    assert is_console_document(console_doc) is True
    pi_console, report_console = load_input(examples / "console" / "dailyplanner-console.json")
    assert pi_console.app.bundle_id == "com.acmeapps.dailyplanner"
    assert report_console, "importing a console doc must produce a coverage report"

    # A raw PipelineInput doc is not a console doc and imports with no coverage.
    raw_doc = json.loads((examples / "console" / "dailyplanner-imported.json").read_text())
    assert is_console_document(raw_doc) is False
    pi_raw, report_raw = load_input(examples / "console" / "dailyplanner-imported.json")
    assert pi_raw.app.bundle_id == "com.acmeapps.dailyplanner"
    assert report_raw == []


def test_console_import_error_surfaces_through_load_input():
    """A blocking console document (missing Primary Category) raises
    ConsoleImportError from load_input, not a generic schema error."""
    doc = json.loads(CONSOLE_PATH.read_text())
    doc["app_level_info"]["fields"] = [
        f for f in doc["app_level_info"]["fields"] if f["field"] != "Primary Category"
    ]
    tmp = CONSOLE_PATH.parent / "_tmp_no_category.json"
    tmp.write_text(json.dumps(doc))
    try:
        load_input(tmp)
        assert False, "expected ConsoleImportError"
    except ConsoleImportError as e:
        assert any("Primary Category" in p for p in e.problems)
    finally:
        tmp.unlink()


def test_whats_new_matches_typographic_apostrophe():
    """App Store Connect renders the label with a curly apostrophe ("What's New",
    U+2019); a document copied from the console carries that form. The importer
    must still pull it into concept.changelog — matching only the straight-quote
    label silently emptied whatsNew and shipped every update as a first release.
    """
    changes = ["added dark mode", "fixed a crash on export"]
    for apostrophe in ("'", "’"):  # straight, then typographic
        doc = json.loads(CONSOLE_PATH.read_text())
        doc["version_level_info"]["fields"].append(
            {"field": f"What{apostrophe}s New", "example_value": changes})
        pi, _report = import_console_document(doc)
        assert pi.concept.changelog == changes, f"apostrophe {apostrophe!r} not matched"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")
