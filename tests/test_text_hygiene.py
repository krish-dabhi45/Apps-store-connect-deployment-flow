"""The four guarantees added to the manufacture contract:

  1. Model typography (em-dash first) never reaches a validator, let alone Apple.
  2. No word appears in two of name / subtitle / keywords / promotionalText.
  3. Apple's caps are never skipped, including on values COMPOSED after the
     repair loop already ran.
  4. Apple's budgets are not left half spent — an unused character ranks for
     nothing.

Each test asserts the shipped value, not an intermediate, because every one of
these previously passed its own step and failed in combination.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.execution.jobs import Job, Phase, Status
from asc_pipeline.execution.output_validate import ValidationBlocked, validate_handler
from asc_pipeline.generation.content_generator import _validate_content
from asc_pipeline.generation.graph import run_manufacture
from asc_pipeline.generation.yaml_io import parse_json
from asc_pipeline.raw_input import Monetization
from asc_pipeline.validators import limits, semantic
from asc_pipeline.validators.age_rating import default_age_rating

CONCEPT = {
    "bundle_id": "com.acme.scan", "sku": "ACME03", "versionString": "1.0.0",
    "copyright": "2026 Acme Inc.", "primaryCategory": "UTILITIES", "locale": "en-US",
    "app_name": "Acme Scan", "pitch": "offline document scanner",
}

# Deliberately filthy: em-dashes as punctuation, an en-dash, curly quotes, an
# ellipsis character, a bullet glyph, a chat-template control token, a literal
# \n escape and a non-breaking space. Every one is something a live model emits.
DIRTY_DESC = (
    "Acme Scan turns a phone into a flatbed — no cloud, no queue.\\n\\n"
    "FEATURES\n"
    "• Reads a page in low light – even a crumpled receipt\n"
    "• Exports a searchable PDF that a “lawyer” will accept\n"
    "• Keeps every file on the handset… nothing is uploaded\n\n"
    "Made for anyone who has ever been asked to “just send a scan of that” "
    "while standing in a car park with one bar of signal. The whole job takes "
    "about eight seconds and the original photo is never altered or removed. "
    "It works the same on a train, in a basement, or on a plane, because none "
    "of it needs a network connection at any point in the process at all. A page "
    "you scanned two years ago opens as fast as one you scanned this morning, "
    "because the index lives beside the files instead of behind a login. Rotate, "
    "reorder, or drop a page and the PDF rebuilds itself in place — the original "
    "capture is kept untouched underneath in case you want it back later on.<|im_end|>"
)

# The same copy after semantic.scrub. Tests that call a validator DIRECTLY get
# this, because on the real path yaml_io has already scrubbed everything by the
# time any validator runs — feeding a raw string in would test a state the
# pipeline cannot reach.
CLEAN_DESC = semantic.scrub(DIRTY_DESC, multiline=True)

CLEAN_CONTENT = {
    "name": "Acme Scan",
    "subtitle": "Paperwork into searchable PDF",
    "description": DIRTY_DESC,
    "keywords": "receipt,invoice,contract,passport,archive",
    "promotionalText": "Point the camera at a page and get a file you can actually "
                       "text to someone — no login, no upload, no waiting on a "
                       "server that is having a bad day.",
    "whatsNew": "", "reviewNotes": "No login required.",
    "ageRating": default_age_rating(),
}


def _client(payload: dict):
    class C:
        async def generate(self, system, user, repair_feedback=None, temperature=None):
            return json.dumps(payload)
    return C()


def _clean_content(**over) -> dict:
    return {**CLEAN_CONTENT, "description": CLEAN_DESC, **over}


def _ship(content: dict, concept: dict | None = None) -> dict:
    out = asyncio.run(run_manufacture(_client(content), concept or CONCEPT))
    assert out["findings"] == [], out["findings"]
    return out["submission"]["listings"][0]


# ---- 1. model typography never survives to the validator or to Apple -------

def test_em_dash_and_friends_are_gone_from_every_shipped_field():
    listing = _ship(CLEAN_CONTENT)
    for field, value in listing.items():
        for junk in ("—", "–", "“", "”", "‘", "’",
                     "…", "•", "<|im_end|>", "\\n", " "):
            assert junk not in value, f"{junk!r} survived in {field}: {value!r}"
    # Folded to ASCII, not deleted — the sentence must still read.
    assert "flatbed - no cloud" in listing["description"]
    assert '"lawyer"' in listing["description"]
    assert "handset... nothing" in listing["description"]
    # The literal \n escape became a real paragraph break, and the bullet glyph
    # became the "- " the prompt asks for.
    assert "\n\nFEATURES\n- Reads a page" in listing["description"]


def test_scrub_runs_before_the_validator_not_after():
    """An em-dash costs 3 UTF-8 bytes and a character of a 30-char cap. If the
    validator saw the raw string it would fail a field the model wrote correctly
    and pay a full regeneration for punctuation nobody asked for."""
    data = parse_json('{"subtitle": "Scan — sign — send", "keywords": "a—b"}')
    assert data["subtitle"] == "Scan - sign - send"
    assert len(data["keywords"].encode("utf-8")) == 3          # was 5 with the em-dash
    assert semantic.check_llm_noise("content.subtitle", data["subtitle"]) == []


def test_scrub_is_idempotent_so_the_backstop_never_false_alarms():
    for text in (DIRTY_DESC, CLEAN_CONTENT["promotionalText"], "already clean"):
        once = semantic.scrub(text, multiline=True)
        assert semantic.scrub(once, multiline=True) == once


def test_the_pre_push_gate_blocks_noise_that_bypassed_manufacture():
    """The console importer builds a plan without ever touching parse_json, so
    the gate cannot assume the scrub already ran."""
    plan = {
        "primary_category": "UTILITIES",
        "app_info_localizations": {"en-US": {"name": "Acme — Scan", "subtitle": "Scans"}},
        "version_localizations": {"en-US": {"description": "d", "keywords": "scan",
                                            "promotionalText": "", "whatsNew": ""}},
    }
    job = Job("j1", Phase.VALIDATE, Status.PENDING, 0, None, {"plan": plan}, 0.0)
    try:
        asyncio.run(validate_handler(job))
    except ValidationBlocked as e:
        assert "llm_noise" in str(e) or "model artifacts" in str(e)
    else:
        raise AssertionError("an em-dash reached the push stage unblocked")


# ---- 2. no word shared across the four fields ------------------------------

def test_a_word_in_two_fields_is_a_repair_finding():
    """Prose is the model's to fix — a machine cannot drop a word from a sentence
    without mangling it, so this is the one overlap that costs a round trip."""
    _d, findings = _validate_content(
        _clean_content(promotionalText="Every invoice you scan lands as a file you "
                                       "can actually send, with no login and no "
                                       "upload to anything at all."), CONCEPT)
    assert any(f.code == "field_overlap" and f.field == "content.promotionalText"
               for f in findings), findings


def test_word_forms_count_as_the_same_word():
    """Apple stems the field, so "archive"/"archives"/"archiving" are one query."""
    findings = semantic.check_field_overlap(
        {"name": "Acme", "subtitle": "Archive every receipt", "keywords": "archiving,scan"})
    assert any(f.field == "keywords" for f in findings)


def test_stopwords_are_not_an_overlap():
    """"the" in two fields wastes nothing — flagging it would loop the model on
    a word it cannot remove from English."""
    assert semantic.check_field_overlap(
        {"name": "Acme", "subtitle": "Scan the paper", "keywords": "receipt,invoice",
         "promotionalText": "Get the file you need, and get on with the day."}) == []


def test_a_keyword_repeating_the_registered_name_is_dropped_not_regenerated():
    """The aggregator ships concept.app_name, which Agent-1 never wrote. A
    collision with it is mechanically decidable, so it costs no LLM round trip."""
    data, findings = _validate_content(
        _clean_content(keywords="scan,receipt,invoice,contract"), CONCEPT)
    assert "scan" not in data["keywords"].split(",")        # "Acme Scan" already ranks for it
    assert not any(f.field == "content.keywords" for f in findings)


# ---- 3. caps are never skipped ---------------------------------------------

def test_the_composed_listing_is_re_checked_not_just_the_model_output():
    """compose_name + dedupe + byte-fit + top-up each guard their own cap, but
    nothing had ever checked their combination — the repair loop only inspected
    raw model output."""
    from asc_pipeline.generation.aso_writer import _fits
    assert _fits("Acme Scan", "Paperwork into searchable PDF", "receipt,invoice") == []
    assert _fits("A" * 31, "ok", "receipt")                       # name over cap
    assert _fits("Acme", "s" * 31, "receipt")                     # subtitle over cap
    assert _fits("Acme", "ok", ",".join(["café"] * 30))      # keywords over 100 BYTES


def test_the_appended_disclosure_can_never_push_description_over_the_cap():
    """description is the one field whose shipped value is assembled AFTER its
    own check, so the reserve arithmetic is measured rather than trusted."""
    concept = {**CONCEPT, "has_purchases": True,
               "monetization": Monetization(subscription_plans=["Weekly"],
                                            terms_url="https://x/t",
                                            privacy_url="https://x/p")}
    data, findings = _validate_content(
        _clean_content(description="w" * (limits.DESCRIPTION_MAX_CHARS - 40)), concept)
    assert any(f.field == "content.description" for f in findings)
    assert len(data["description"]) <= limits.DESCRIPTION_MAX_CHARS or findings


def test_every_shipped_field_is_inside_its_cap():
    listing = _ship(CLEAN_CONTENT)
    assert len(listing["name"]) <= limits.NAME_MAX_CHARS
    assert len(listing["subtitle"]) <= limits.SUBTITLE_MAX_CHARS
    assert len(listing["description"]) <= limits.DESCRIPTION_MAX_CHARS
    assert len(listing["promotionalText"]) <= limits.PROMOTIONAL_TEXT_MAX_CHARS
    assert len(listing["keywords"].encode("utf-8")) <= limits.KEYWORDS_MAX_BYTES


# ---- 4. budgets are not left half spent ------------------------------------

def test_a_half_spent_field_is_a_finding():
    _d, findings = _validate_content(_clean_content(subtitle="Scans"), CONCEPT)
    assert any(f.code == "budget_underused" and f.field == "content.subtitle"
               for f in findings)


def test_a_field_WE_trimmed_is_never_blamed_for_being_short():
    """The trim cuts an over-long subtitle at a word boundary, which can land it
    under the floor. Failing the model for our own cut is an unbreakable loop."""
    long_subtitle = "Turn any paperwork whatsoever into a searchable document"
    data, findings = _validate_content(_clean_content(subtitle=long_subtitle), CONCEPT)
    assert len(data["subtitle"]) <= limits.SUBTITLE_MAX_CHARS      # it was trimmed
    assert not any(f.code == "budget_underused" and f.field == "content.subtitle"
                   for f in findings)


def test_keywords_are_exempt_because_the_aso_top_up_fills_them_by_machine():
    """The model is never asked to count to 100 bytes — the ASO writer tops the
    field up from the verified table, so a short keyword list is not its fault."""
    _d, findings = _validate_content(_clean_content(keywords="receipt"), CONCEPT)
    assert not any(f.code == "budget_underused" and f.field == "content.keywords"
                   for f in findings)


if __name__ == "__main__":
    import sys
    mod = sys.modules[__name__]
    for name in [n for n in dir(mod) if n.startswith("test_")]:
        getattr(mod, name)()
        print("ok", name)
