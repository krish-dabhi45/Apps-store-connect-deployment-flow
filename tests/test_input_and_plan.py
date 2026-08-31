"""Offline tests: Input Validator, deploy shaping, hashcash, poller."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.execution.auth.session import SessionAuth, SessionAuthUnavailable, _leading_zero_bits, make_hashcash
from asc_pipeline.execution.plan import to_deploy_plan
from asc_pipeline.execution.poller import PollTimeout, poll_until_ready
from asc_pipeline.halt import InputBlocked
from asc_pipeline.input_validator import to_concept, validate_input
import hashlib

VALID = {
    "app": {"bundle_id": "com.acme.photo", "sku": "S1", "primary_category": "PHOTO_AND_VIDEO",
            "version_string": "1.0.0", "copyright": "2026 Acme", "primary_locale": "en-US"},
    "concept": {"pitch": "A fast photo editor."},
    "legal": {"uses_non_exempt_encryption": False,
              "content_rights_declaration": "DOES_NOT_USE_THIRD_PARTY_CONTENT",
              "dsa_trader_status_confirmed": True},
}


def test_valid_input_passes():
    pi = validate_input(VALID)
    assert pi.app.bundle_id == "com.acme.photo"
    c = to_concept(pi)
    assert c["versionString"] == "1.0.0" and c["primaryCategory"] == "PHOTO_AND_VIDEO"


def test_shipped_examples_all_validate_and_normalize():
    """Every file in examples/ must parse, validate, and produce a clean
    normalized block — otherwise the documented samples rot silently."""
    import json

    from asc_pipeline.console_importer import load_input
    from asc_pipeline.generation.field_normalizer import normalize_fields
    from asc_pipeline.validators import normalize_rules

    examples = sorted((Path(__file__).resolve().parents[1] / "examples").glob("*.json"))
    assert examples, "examples/ is empty"
    for path in examples:
        pi, _report = load_input(path)  # accepts either raw or console-shaped inputs
        findings = normalize_rules.validate_normalized(normalize_fields(to_concept(pi)))
        assert not findings, f"{path.name}: {[f.message for f in findings]}"


def test_release_availability_price_reach_the_deploy_plan():
    """Full chain: input.json -> to_concept -> normalize_fields -> plan.

    Before these fields existed, the normalizer emitted MANUAL/null/null and the
    pricing and availability branches in push_api_handler always returned early —
    that code was unreachable. This asserts the wiring end to end.
    """
    from asc_pipeline.generation.field_normalizer import normalize_fields

    pi = validate_input({**VALID,
                         "release": {"release_type": "AFTER_APPROVAL"},
                         "availability": {"territories": ["IND", "USA"]},
                         "price": {"base_territory": "USA", "amount": "2.99", "currency": "USD"}})
    normalized = normalize_fields(to_concept(pi))
    plan = to_deploy_plan(
        {"bundle_id": pi.app.bundle_id, "sku": pi.app.sku, "versionString": "1.0.0",
         "copyright": normalized["copyright"], "listings": [], **normalized},
        primary_category="PHOTO_AND_VIDEO", content_rights=pi.legal.content_rights_declaration,
        uses_non_exempt_encryption=False, manual_submit=True, skip_session=True)

    assert plan["release_type"] == "AFTER_APPROVAL"
    assert plan["territories"] == ["IND", "USA"]
    assert plan["price_point"] == {"baseTerritory": "USA", "amount": "2.99", "currency": "USD"}


def test_scheduled_release_requires_a_date():
    try:
        validate_input({**VALID, "release": {"release_type": "SCHEDULED"}})
    except InputBlocked as e:
        assert "scheduled_release_date" in str(e)
    else:
        raise AssertionError("SCHEDULED without a date must be blocked")


def test_date_without_scheduled_release_type_is_blocked():
    try:
        validate_input({**VALID,
                        "release": {"release_type": "MANUAL", "scheduled_release_date": "2099-01-01"}})
    except InputBlocked as e:
        assert "SCHEDULED" in str(e)
    else:
        raise AssertionError("a date on a non-SCHEDULED release must be blocked")


def test_all_territories_and_explicit_list_are_mutually_exclusive():
    try:
        validate_input({**VALID,
                        "availability": {"all_territories": True, "territories": ["USA"]}})
    except InputBlocked:
        return
    raise AssertionError("all_territories + territories must be blocked")


def test_lowercase_territory_is_blocked():
    try:
        validate_input({**VALID, "availability": {"territories": ["usa"]}})
    except InputBlocked:
        return
    raise AssertionError("territories must be uppercase alpha-3")


def test_minimal_input_fills_every_fleet_default():
    """A minimal input carries only per-app keys; every listed field defaults."""
    pi = validate_input({
        "app": {"bundle_id": "com.acme.min", "primary_category": "PHOTO_AND_VIDEO"},
        "concept": {"pitch": "A fast photo editor."},
        "urls": {"privacy_policy_url": "https://acme.com/privacy"},
    })
    assert pi.app.sku == pi.app.bundle_id == "com.acme.min"   # sku := bundle_id
    assert pi.app.version_string == "1.0"
    assert pi.app.copyright == "2026 Beetonz Infotech"
    assert pi.app.primary_locale == "en-US"
    assert pi.app.platform == "IOS"
    assert pi.app.user_access is None
    assert pi.legal.uses_non_exempt_encryption is False
    assert pi.legal.content_rights_declaration == "DOES_NOT_USE_THIRD_PARTY_CONTENT"
    assert pi.legal.dsa_trader_status_confirmed is True
    assert pi.privacy.collects_data is False
    assert pi.deploy.manual_submit is True and pi.deploy.skip_session is False
    assert pi.availability.all_territories is False and pi.availability.territories == []
    # price defaults to the free tier
    assert (pi.price.base_territory, pi.price.amount, pi.price.currency) == ("USA", "0.00", "USD")


def test_privacy_choices_and_monetization_privacy_mirror_the_policy_url():
    pi = validate_input({
        "app": {"bundle_id": "com.acme.min", "primary_category": "PHOTO_AND_VIDEO"},
        "concept": {"pitch": "x"},
        "urls": {"privacy_policy_url": "https://acme.com/privacy"},
    })
    assert pi.urls.privacy_choices_url == "https://acme.com/privacy"
    assert pi.monetization.privacy_url == "https://acme.com/privacy"


def test_explicit_privacy_choices_url_is_not_overwritten():
    pi = validate_input({
        "app": {"bundle_id": "com.acme.min", "primary_category": "PHOTO_AND_VIDEO"},
        "concept": {"pitch": "x"},
        "urls": {"privacy_policy_url": "https://acme.com/privacy",
                 "privacy_choices_url": "https://acme.com/choices"},
    })
    assert pi.urls.privacy_choices_url == "https://acme.com/choices"


def test_missing_encryption_key_defaults_false():
    """Fleet default: an omitted uses_non_exempt_encryption is the standard
    no-encryption declaration, not a block."""
    ok = {**VALID, "legal": {k: v for k, v in VALID["legal"].items() if k != "uses_non_exempt_encryption"}}
    assert validate_input(ok).legal.uses_non_exempt_encryption is False


def test_explicit_false_encryption_is_allowed():
    ok = {**VALID, "legal": {**VALID["legal"], "uses_non_exempt_encryption": False}}
    assert validate_input(ok).legal.uses_non_exempt_encryption is False


def test_bad_content_rights_enum_blocks():
    bad = {**VALID, "legal": {**VALID["legal"], "content_rights_declaration": "MAYBE"}}
    try:
        validate_input(bad)
        assert False
    except InputBlocked:
        pass


def test_dsa_unconfirmed_blocks():
    bad = {**VALID, "legal": {**VALID["legal"], "dsa_trader_status_confirmed": False}}
    try:
        validate_input(bad)
        assert False
    except InputBlocked as e:
        assert any(f.code == "dsa_unconfirmed" for f in e.findings)


def test_to_deploy_plan_splits_resources():
    submission = {
        "bundle_id": "com.acme.photo", "sku": "S1", "versionString": "1.0.0",
        "copyright": "2026 Acme",
        "listings": [{"locale": "en-US", "name": "Acme", "subtitle": "Fast",
                      "description": "Edit.", "keywords": "a,b", "promotionalText": "New",
                      "whatsNew": "Fix", "marketingUrl": "https://m", "supportUrl": "https://s"}],
    }
    plan = to_deploy_plan(submission, primary_category="PHOTO_AND_VIDEO",
                          content_rights="DOES_NOT_USE_THIRD_PARTY_CONTENT",
                          uses_non_exempt_encryption=False, manual_submit=True, skip_session=True)
    assert plan["app_info_localizations"]["en-US"] == {"name": "Acme", "subtitle": "Fast"}
    vl = plan["version_localizations"]["en-US"]
    assert vl["description"] == "Edit." and vl["marketingUrl"] == "https://m"
    assert "name" not in vl  # name belongs to app-info localization, not version localization
    assert plan["version"] == {"versionString": "1.0.0", "copyright": "2026 Acme"}


def test_standard_privacy_label_is_in_every_plan():
    """App Privacy is fleet policy, not an input field: a plan built from an
    input that says nothing about privacy must carry exactly the standard
    ad-SDK label (Device ID + Advertising Data tracking, Performance Data
    analytics) — matching what App Store Connect renders as Data Used to Track
    You / Data Linked to You / Data Not Linked to You."""
    from asc_pipeline.validators.privacy_catalog import STANDARD_PRIVACY_USAGES

    plan = to_deploy_plan(
        {"bundle_id": "com.acme.photo", "sku": "S1", "versionString": "1.0.0",
         "copyright": "2026 Acme", "listings": []},
        primary_category="PHOTO_AND_VIDEO", content_rights="DOES_NOT_USE_THIRD_PARTY_CONTENT",
        uses_non_exempt_encryption=False, manual_submit=True, skip_session=False)
    assert plan["privacy_usages"] == STANDARD_PRIVACY_USAGES
    by_type = {u["dataType"]: u for u in plan["privacy_usages"]}
    assert by_type["Device ID"]["usedForTracking"] and not by_type["Device ID"]["linkedToIdentity"]
    assert by_type["Advertising Data"]["purposes"] == ["Analytics", "Third-Party Advertising"]
    assert not by_type["Performance Data"]["linkedToIdentity"]
    assert by_type["Performance Data"]["purposes"] == ["Third-Party Advertising", "Analytics"]


def test_app_specific_privacy_adds_to_standard_never_replaces():
    """An input's own declaration is unioned with the standard label: extra data
    types are appended, and an overlapping type merges purposes and can only
    strengthen (never weaken) the linked/tracking flags."""
    plan = to_deploy_plan(
        {"bundle_id": "com.acme.photo", "sku": "S1", "versionString": "1.0.0",
         "copyright": "2026 Acme", "listings": []},
        primary_category="PHOTO_AND_VIDEO", content_rights="DOES_NOT_USE_THIRD_PARTY_CONTENT",
        uses_non_exempt_encryption=False, manual_submit=True, skip_session=False,
        privacy_data_types=[
            {"dataType": "Photos or Videos", "linkedToIdentity": False,
             "usedForTracking": False, "purposes": ["App Functionality"]},
            # Weaker Device ID claim than the standard's: must union, not replace.
            {"dataType": "Device ID", "linkedToIdentity": False,
             "usedForTracking": False, "purposes": ["App Functionality"]},
        ])
    by_type = {u["dataType"]: u for u in plan["privacy_usages"]}
    assert set(by_type) == {"Device ID", "Advertising Data", "Performance Data", "Photos or Videos"}
    assert by_type["Photos or Videos"]["purposes"] == ["App Functionality"]
    device = by_type["Device ID"]
    # tracking=False in the input must not weaken the standard's tracking=True;
    # linked stays False (both the standard and the input say False).
    assert device["usedForTracking"] and not device["linkedToIdentity"]
    assert device["purposes"] == ["Analytics", "Third-Party Advertising", "App Functionality"]


def test_standard_label_expands_to_valid_iris_records():
    """usage_records must expand the standard label into the exact
    (category, purpose, protection) triples the Iris push POSTs."""
    from asc_pipeline.validators import privacy_catalog

    records = set(privacy_catalog.usage_records(privacy_catalog.STANDARD_PRIVACY_USAGES))
    assert records == {
        ("DEVICE_ID", "ANALYTICS", "DATA_NOT_LINKED_TO_YOU"),
        ("DEVICE_ID", "ANALYTICS", "DATA_USED_TO_TRACK_YOU"),
        ("DEVICE_ID", "THIRD_PARTY_ADVERTISING", "DATA_NOT_LINKED_TO_YOU"),
        ("DEVICE_ID", "THIRD_PARTY_ADVERTISING", "DATA_USED_TO_TRACK_YOU"),
        ("ADVERTISING_DATA", "ANALYTICS", "DATA_LINKED_TO_YOU"),
        ("ADVERTISING_DATA", "ANALYTICS", "DATA_USED_TO_TRACK_YOU"),
        ("ADVERTISING_DATA", "THIRD_PARTY_ADVERTISING", "DATA_LINKED_TO_YOU"),
        ("ADVERTISING_DATA", "THIRD_PARTY_ADVERTISING", "DATA_USED_TO_TRACK_YOU"),
        ("PERFORMANCE_DATA", "THIRD_PARTY_ADVERTISING", "DATA_NOT_LINKED_TO_YOU"),
        ("PERFORMANCE_DATA", "ANALYTICS", "DATA_NOT_LINKED_TO_YOU"),
    }


def test_input_without_privacy_section_validates():
    """`privacy` is no longer required in input.json even when the session phase
    will run — the standard label covers it (the old collects_data hard-block
    is gone)."""
    pi = validate_input({**VALID, "deploy": {"manual_submit": True, "skip_session": False}})
    assert pi.privacy.collects_data is False and pi.privacy.data_types == []


def test_hashcash_valid_proof_of_work():
    bits = 12
    header = make_hashcash(bits, "CHALLENGE123")
    assert header.startswith(f"1:{bits}:")
    assert header.endswith(":CHALLENGE123::" + header.rsplit(":", 1)[1])  # counter is decimal
    assert _leading_zero_bits(hashlib.sha1(header.encode()).digest()) >= bits


def test_session_auth_requires_state():
    try:
        SessionAuth(apple_id="x@y.com", storage_state_path=None).ensure_authenticated()
        assert False
    except SessionAuthUnavailable:
        pass


class _StateClient:
    def __init__(self, states):
        self._states = list(states)

    async def app_version_state(self, version_id):
        return self._states.pop(0) if self._states else "READY_FOR_DISTRIBUTION"


def test_poller_reaches_ready():
    clock = {"t": 0.0}

    async def sleep(d):
        clock["t"] += d

    c = _StateClient(["PREPARE_FOR_SUBMISSION", "WAITING_FOR_REVIEW", "READY_FOR_DISTRIBUTION"])
    state = asyncio.run(poll_until_ready(c, "V1", 30, 3600, clock=lambda: clock["t"], sleep=sleep))
    assert state == "READY_FOR_DISTRIBUTION"


def test_poller_times_out():
    clock = {"t": 0.0}

    async def sleep(d):
        clock["t"] += d

    c = _StateClient(["IN_REVIEW"] * 1000)
    try:
        asyncio.run(poll_until_ready(c, "V1", 30, 60, clock=lambda: clock["t"], sleep=sleep))
        assert False
    except PollTimeout:
        pass


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")
