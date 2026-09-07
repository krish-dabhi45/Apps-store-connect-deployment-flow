"""Offline tests for the monetization / subscription-disclosure path:

  - SKU defaults to the bundle id when omitted
  - the deterministic purchase-disclosure block (exact wording, matches Apple's
    required subscription statement)
  - the disclosure is appended to the description, counted against the 4000-char
    cap, and never stacked twice on a repair retry
  - whatsNew is required exactly when a changelog is supplied
  - promotionalText is a required field
  - auto-renewable subscriptions without functional Terms/Privacy URLs hard-block
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.generation.content_generator import _validate_content
from asc_pipeline.generation.disclosure import (
    append_disclosure,
    build_purchase_disclosure,
)
from asc_pipeline.halt import InputBlocked
from asc_pipeline.input_validator import to_concept, validate_input
from asc_pipeline.raw_input import Monetization
from asc_pipeline.validators.age_rating import default_age_rating

_BASE = {
    "app": {"bundle_id": "com.acme.pro", "primary_category": "PRODUCTIVITY",
            "version_string": "2.1.0", "copyright": "2026 Acme", "primary_locale": "en-US"},
    "concept": {"pitch": "a pro editor"},
    "legal": {"uses_non_exempt_encryption": False,
              "content_rights_declaration": "DOES_NOT_USE_THIRD_PARTY_CONTENT",
              "dsa_trader_status_confirmed": True},
}


def _input(**over):
    doc = {k: dict(v) if isinstance(v, dict) else v for k, v in _BASE.items()}
    for k, v in over.items():
        doc[k] = v
    return validate_input(doc)


# ---- SKU default ----------------------------------------------------------

def test_sku_defaults_to_bundle_id_when_omitted():
    assert _input().app.sku == "com.acme.pro"


def test_explicit_sku_is_overridden_by_bundle_id():
    """SKU is forced equal to the bundle id; any provided value is discarded so
    the two can never drift apart."""
    pi = _input(app={**_BASE["app"], "sku": "ACME-PRO-01"})
    assert pi.app.sku == "com.acme.pro"


# ---- disclosure wording ---------------------------------------------------

def test_full_subscription_disclosure_matches_apple_wording():
    m = Monetization(subscription_plans=["Weekly", "Yearly"],
                     one_time_purchases=["credit packs"],
                     terms_url="https://x.example/terms",
                     privacy_url="https://x.example/privacy")
    assert build_purchase_disclosure(m) == (
        "Subscription Details\n"
        "- Weekly and yearly plans, plus one-time credit packs\n"
        "- Payment is charged to your Apple Account at confirmation of purchase\n"
        "- Subscriptions auto-renew unless canceled at least 24 hours before the end of the period\n"
        "- Manage or cancel anytime in Apple Account settings\n"
        "Terms: https://x.example/terms\n"
        "Privacy: https://x.example/privacy"
    )


def test_one_time_only_omits_auto_renew_lines():
    m = Monetization(one_time_purchases=["credit packs"], terms_url="https://x/t")
    block = build_purchase_disclosure(m)
    assert block.startswith("In-App Purchase Details")
    assert "auto-renew" not in block  # claiming renewal for a one-time pack would be false
    assert "Manage or cancel" not in block


def test_no_purchases_yields_empty_block():
    assert build_purchase_disclosure(Monetization()) == ""


def test_append_is_idempotent_on_the_heading():
    m = Monetization(subscription_plans=["Weekly"], terms_url="https://x/t", privacy_url="https://x/p")
    once = append_disclosure("A description.", m)
    twice = append_disclosure(once, m)
    assert twice == once
    assert once.count("Subscription Details") == 1


# ---- content validation ---------------------------------------------------

def _good_content(**over):
    # Compliant with the FLOORS as well as the caps, and with no word shared
    # between name/subtitle/keywords/promotionalText — a stub listing is no longer
    # a passing generation, so a fixture standing in for one cannot be a stub.
    d = {"name": "Acme Photo Editor Studio", "subtitle": "Edit faster out in the field",
         "description": ("Trim a photo, fix the light, and post it before the "
                         "moment is stale.\n\nFEATURES\n"
                         "- Pull detail back out of a blown sky\n"
                         "- Straighten a horizon by dragging it level\n"
                         "- Batch the same look across a whole card\n"
                         "- Send a 16-bit TIFF to a print lab, or a small JPEG to a "
                         "group chat\n\n") + ("Made for people who shoot more than "
                         "they sort. " * 12).strip(),
         "keywords": ("retouch,collage,exposure,blur,resize,portrait,vintage,frame,"
                      "sticker,contrast,shadow"),
         "promotionalText": "Dark mode arrives, and the sliders now respond while "
                            "you drag instead of after you let go. Nothing leaves "
                            "the handset, and nothing asks you for a login.",
         "whatsNew": "- added dark mode", "ageRating": default_age_rating()}
    d.update(over)
    return d


def test_disclosure_is_appended_during_validation_and_counted():
    pi = _input(concept={"pitch": "x", "changelog": ["added dark mode"]},
                monetization={"subscription_plans": ["Weekly"],
                              "terms_url": "https://x/t", "privacy_url": "https://x/p"})
    out, findings = _validate_content(_good_content(), to_concept(pi))
    assert findings == []
    assert "Subscription Details" in out["description"]
    assert len(out["description"]) <= 4000


def test_description_budget_reserves_room_for_the_block():
    """model text is held to (4000 - block) so model text + the appended
    disclosure never blows Apple's 4000-char cap. An over-budget description is
    TRIMMED to the reduced budget deterministically (same as name/subtitle/
    promotionalText) rather than bounced back to the model — a reasoning model
    cannot count characters, so a regeneration round is minutes spent to land
    over by a different amount."""
    pi = _input(monetization={"subscription_plans": ["Weekly", "Yearly"],
                              "one_time_purchases": ["credit packs"],
                              "terms_url": "https://x/t", "privacy_url": "https://x/p"})
    concept = to_concept(pi)
    block_len = len(build_purchase_disclosure(pi.monetization)) + 2

    # A description that fits under 4000 on its own but NOT once the block is
    # added: trimmed to the reduced budget, no finding, ships model+block <= 4000.
    over = "w" * (4000 - block_len + 50)
    out, findings = _validate_content(_good_content(description=over), concept)
    assert not any(f.field == "content.description" for f in findings)
    assert len(out["description"]) <= 4000
    assert out["description"].rstrip().endswith("Privacy: https://x/p")  # block is the tail

    # A description that fits the reduced budget passes and ships model+block <= 4000.
    fits = "w" * (4000 - block_len - 10)
    out, findings2 = _validate_content(_good_content(description=fits), concept)
    assert not any(f.field == "content.description" for f in findings2)
    assert out["description"].rstrip().endswith("Privacy: https://x/p")  # block is the tail
    assert len(out["description"]) <= 4000


def test_whatsnew_required_when_changelog_present():
    pi = _input(concept={"pitch": "x", "changelog": ["added dark mode"]})
    _, findings = _validate_content(_good_content(whatsNew=""), to_concept(pi))
    assert any(f.field == "content.whatsNew" for f in findings)


def test_whatsnew_may_be_empty_for_first_release():
    pi = _input(concept={"pitch": "x"})  # no changelog
    _, findings = _validate_content(_good_content(whatsNew=""), to_concept(pi))
    assert not any(f.field == "content.whatsNew" for f in findings)


def test_promotional_text_is_required():
    pi = _input(concept={"pitch": "x"})
    _, findings = _validate_content(_good_content(promotionalText=""), to_concept(pi))
    assert any(f.field == "content.promotionalText" for f in findings)


# ---- input hard-blocks ----------------------------------------------------

def test_subscriptions_without_urls_are_blocked():
    try:
        _input(monetization={"subscription_plans": ["Weekly"]})
        assert False, "expected InputBlocked"
    except InputBlocked as e:
        msg = str(e)
        assert "terms_url" in msg and "privacy_url" in msg


def test_subscriptions_with_placeholder_url_are_blocked():
    try:
        _input(monetization={"subscription_plans": ["Weekly"],
                             "terms_url": "[your URL]", "privacy_url": "[your URL]"})
        assert False, "expected InputBlocked"
    except InputBlocked as e:
        assert "must be a real http(s) URL" in str(e)


def test_one_time_purchases_need_no_urls():
    pi = _input(monetization={"one_time_purchases": ["credit packs"]})
    assert pi.monetization.has_purchases and not pi.monetization.has_subscriptions


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")
