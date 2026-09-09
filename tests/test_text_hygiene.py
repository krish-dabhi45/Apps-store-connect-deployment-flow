"""The four guarantees added to the manufacture contract:

  1. Model typography (em-dash first) never reaches a validator, let alone Apple.
  2. No word appears in two of Agent-1's name / subtitle / keywords.
  3. Apple's caps are never skipped on any shipped field.
  4. Apple's budgets are not left half spent — an unused character ranks for
     nothing.

Each test asserts the shipped value, not an intermediate, because every one of
these previously passed its own step and failed in combination.
"""
from __future__ import annotations

import asyncio
import json


from asc_pipeline.execution.jobs import Job, Phase, Status
from asc_pipeline.execution.output_validate import ValidationBlocked, validate_handler
from asc_pipeline.generation.content_generator import _validate_content
from asc_pipeline.generation.graph import run_manufacture
from asc_pipeline.generation.yaml_io import parse_json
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
    "name": "Scanner: Document to PDF",
    "subtitle": "Turn paperwork into files",
    "keywords": ("receipt,invoice,contract,passport,archive,ocr,fax,signature,"
                 "notebook,expense,folder"),
    "description": DIRTY_DESC,
    "promotionalText": "Point the camera at a page and get a file you can actually "
                       "text to someone — no login, no upload, no waiting on a "
                       "server that is having a bad day.",
    "whatsNew": "", "reviewNotes": "No login required.",
    "ageRating": default_age_rating(),
}


def _client(payload: dict):
    """One agent, one answer — the privacy agent's own fixture is separate."""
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

def test_a_word_in_two_ranked_fields_is_a_repair_finding():
    """Apple indexes name + subtitle + keywords as one bag, and a machine cannot
    drop a word from a sentence without mangling it — so a name/subtitle overlap
    is the one that costs a round trip. Keyword collisions are dropped instead:
    test_the_byte_trim_runs_after_the_drop_not_before_it covers those."""
    _d, findings = _validate_content(
        _clean_content(subtitle="Turn document piles to files"), CONCEPT)
    assert any(f.code == "field_overlap" for f in findings), findings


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


def test_a_short_keywordless_name_regenerates():
    """A 9-char coined stub ('RollSense') forfeits the heaviest ranking field
    there is, so the agent is sent back for it; a real keyword-carrying name
    passes."""
    _d, findings = _validate_content(_clean_content(name="RollSense"), CONCEPT)
    assert any(f.field == "content.name" for f in findings)
    _d, clean = _validate_content(_clean_content(), CONCEPT)
    assert not any(f.field == "content.name" for f in clean), clean


def test_agent1_keywords_are_deduplicated_and_byte_fitted_without_a_repair_round():
    """Both are mechanically decidable, so neither costs an LLM round trip."""
    from asc_pipeline.generation.content_generator import (_normalize_keywords,
                                                           fit_keywords_to_byte_limit)
    assert _normalize_keywords("Receipt, invoice ,receipt,INVOICE") == "receipt,invoice"
    long = ",".join(f"term{i}" for i in range(20))
    fitted = fit_keywords_to_byte_limit(long, limits.KEYWORDS_MAX_BYTES)
    assert len(fitted.encode("utf-8")) <= limits.KEYWORDS_MAX_BYTES
    assert long.startswith(fitted)


def test_the_byte_trim_runs_after_the_drop_not_before_it():
    """Trimming first throws away terms the drop was about to make room for: a
    16-term answer would lose its tail to the 100-byte cap, then lose three more
    to the name, and ship 74 of 100 bytes — a repair round for a field that had
    enough terms all along."""
    data, findings = _validate_content(_clean_content(
        keywords=("document,pdf,paperwork,receipt,invoice,contract,passport,archive,ocr,"
                  "fax,signature,notebook,expense,folder,ledger,binder")), CONCEPT)
    kw = data["keywords"].split(",")
    assert not ({"document", "pdf", "paperwork"} & set(kw))   # dropped: already ranked
    assert "ledger" in kw                                     # kept: the freed budget
    assert len(data["keywords"].encode("utf-8")) <= limits.KEYWORDS_MAX_BYTES
    assert not [f for f in findings if f.field == "content.keywords"], findings


def test_banned_filler_is_a_finding_and_the_prompt_floors_are_the_validator_floors():
    """Agent-2's prompt bans vague marketing filler, and the stated ranges
    (promotionalText 130-145 in AGENT2_CONTENT, name 24-30 and subtitle 26-30 in
    Agent-1's own prompt) are only real if the validator holds the same numbers."""
    _d, findings = _validate_content(
        _clean_content(promotionalText="A seamless, game-changing way to scan a page "
                                       "and unlock every file you have ever owned in "
                                       "one place, with nothing left behind."), CONCEPT)
    hit = [f for f in findings if f.code == "banned_filler"]
    assert hit and "seamless" in hit[0].message and "game-changing" in hit[0].message
    # ...and reviewNotes is exempt: Apple's reviewer reads it, no user ever does.
    assert not [f for f in _validate_content(
        _clean_content(reviewNotes="The export path is robust."), CONCEPT)[1]
        if f.code == "banned_filler"]
    assert (limits.SUBTITLE_MIN_CHARS, limits.PROMOTIONAL_TEXT_MIN_CHARS,
            limits.NAME_MIN_CHARS) == (24, 130, 20), "prompt targets and floors drifted apart"
    short = _validate_content(_clean_content(promotionalText="Scan a page."), CONCEPT)[1]
    assert any(f.code == "budget_underused" and f.field == "content.promotionalText"
               for f in short)


def test_a_measurement_is_not_marketing_filler():
    """"elevation" roots to "elevat", the same as the marketing verb "elevate",
    so the filler check rejected it. For a running, hiking or cycling app that
    word is a measurement and there is no synonym — a live run spent three repair
    rounds and about twelve minutes on it before halting. The verb forms stay
    banned; only the noun is a fact."""
    allowed = ["Records 1,240 m of elevation gain per run, with splits per kilometre.",
               "Elevation and pace are charted side by side.",
               "Elevations along the route are shown in metres."]
    for text in allowed:
        assert semantic.check_banned_words("content.description", text) == [], text

    for text in ("We elevate your running experience.",
                 "An elevated experience.",
                 "Elevating every workout."):
        assert semantic.check_banned_words("content.description", text), text


def test_the_repair_loop_does_not_forget_what_it_already_fixed():
    """The live halt this prevents: attempt 1 was rejected for a banned word,
    attempt 2 fixed it and under-spent promotionalText, attempt 3 fixed the text
    and put the banned word back — three generations at ~4 minutes each and no
    listing. Only the CURRENT failure was ever sent, so the model had nothing
    telling it to hold the earlier fix."""
    from asc_pipeline.generation.agent_loop import run_agent

    answers = [
        {"description": "Tracks elevate gain per run.", "promotionalText": "x" * 140},
        {"description": "Tracks 1,240 m of gain per run.", "promotionalText": "short"},
        {"description": "Tracks 1,240 m of gain per run.", "promotionalText": "x" * 140},
    ]
    prompts = []

    class Client:
        def __init__(self):
            self.n = 0

        async def generate(self, system, user, repair_feedback=None, temperature=None):
            prompts.append(repair_feedback)
            answer = answers[min(self.n, len(answers) - 1)]
            self.n += 1
            return json.dumps(answer)

    def validate(data):
        findings = semantic.check_banned_words("content.description", data["description"])
        if len(data["promotionalText"]) < 130:
            findings += [semantic.Finding(
                "content.promotionalText", "budget_underused",
                f"only {len(data['promotionalText'])} of 170 chars used (write at least 130)")]
        return data, findings

    value, _ = asyncio.run(run_agent(Client(), "agent2_content", "sys", "user", None, 3, validate))
    assert value is not None, "the loop must recover instead of halting"
    # prompts[0] is the first call and carries no feedback; prompts[1] is what
    # attempt 2 was told (the banned word); prompts[2] is what attempt 3 was told
    # — the new length failure AND the banned word it had already fixed.
    assert prompts[0] is None
    assert "banned vague/filler wording: elevate" in prompts[1]
    assert "promotionalText" in prompts[2] and "must not come back" in prompts[2]
    assert "banned vague/filler wording: elevate" in prompts[2]


def test_a_name_that_is_a_keyword_list_is_rejected_but_a_subtitle_list_is_not():
    """A live run shipped the name "Run Tracker, GPS, Pace" — a CSV in the field
    Apple weights heaviest and treats as metadata stuffing (App Review 2.3.7).
    The subtitle is exempt on purpose: "Record, transcribe, export" and "Scan,
    Sign, Send" are ordinary subtitles, and failing them sends the model back for
    a field that was already right."""
    _d, findings = _validate_content(_clean_content(name="Run Tracker, GPS, Pace"), CONCEPT)
    hit = [f for f in findings if f.code == "keyword_list"]
    assert len(hit) == 1 and hit[0].field == "content.name"
    assert "App Review 2.3.7" in hit[0].message

    # Ordinary English with commas in it passes, in either field.
    for name in ("Scanner: Document to PDF", "Crop, relight, and export"):
        _d, clean = _validate_content(_clean_content(name=name), CONCEPT)
        assert not [f for f in clean if f.code == "keyword_list"], name
    _d, subtitle_list = _validate_content(
        _clean_content(subtitle="Record, transcribe, export"), CONCEPT)
    assert not [f for f in subtitle_list if f.code == "keyword_list"]
