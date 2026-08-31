"""Offline tests for the manufacture graph (3 guardrail agents) with fake JSON clients."""

import asyncio
import datetime as _dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.generation.graph import run_manufacture
from asc_pipeline.validators.age_rating import default_age_rating

CONCEPT = {
    "bundle_id": "com.acme.photo", "sku": "ACME01", "versionString": "1.0.0",
    "copyright": "2026 Acme Inc.", "primaryCategory": "PHOTO_AND_VIDEO", "locale": "en-US",
    "pitch": "fast photo editor",
}

# A REALISTIC Agent-1 answer, not a stub: the validator now enforces the floors
# as well as the caps (a half-spent field forfeits search surface) and forbids a
# word appearing in two of name/subtitle/keywords/promotionalText, so a fixture
# that is not a shippable listing no longer represents a passing generation.
CONTENT = {
    "name": "Acme Photo", "subtitle": "Cut, crop, and relight",
    "description": 'Acme Photo opens a raw shot and gets it ready to post before your coffee goes cold. It runs on the phone, so nothing uploads and nothing waits on a server queue.\n\nFEATURES\n- Lift shadows and pull back blown highlights with one slider each\n- Crop to the sizes Instagram, a print lab, or a passport office expect\n- Batch-apply the same look to a whole roll from a shoot\n- Retouch skin, dust, and sensor spots without leaving a smudge\n- Save a preset once and reach it from the top of the tray every time\n- Export as JPEG, PNG, HEIC, or 16-bit TIFF at any size you name\n\nBuilt for anyone who shoots more than they have time to sort: event photographers clearing a card, sellers listing stock, parents rescuing the one good frame from a burst of forty. Every change is undoable and the original file is never overwritten.',
    "keywords": "editor,filter,retouch,exposure,collage",
    "promotionalText": "Pick a shot, brighten the shadows, and share it in seconds "
                       "without waiting on a slow desktop program.",
    "whatsNew": "",
    "reviewNotes": "No login required.", "ageRating": default_age_rating(),
}
def test_repair_feedback_names_the_failing_field():
    """`name` and `subtitle` share a 30-char limit, so a bare "38 chars > 30 char
    limit" leaves the model guessing which to shorten — and each wrong guess costs
    a full regeneration. The feedback must carry the field name."""
    from asc_pipeline.generation.agent_loop import run_agent
    from asc_pipeline.validators import semantic

    seen = {}

    class Client:
        def __init__(self):
            self.n = 0

        async def generate(self, system, user, repair_feedback=None, temperature=None):
            self.n += 1
            seen["feedback"] = repair_feedback
            return json.dumps({"subtitle": "x" * 38 if self.n == 1 else "short"})

    def parse_validate(d):
        return d, semantic.check_char_limit("content.subtitle", d.get("subtitle", ""), 30)

    value, _ = asyncio.run(run_agent(Client(), "agent1", "sys", "user", None, 3, parse_validate))
    assert value is not None                              # recovered on attempt 2
    assert "content.subtitle" in seen["feedback"]         # field named
    assert "38 chars > 30 char limit" in seen["feedback"]  # reason preserved


def test_manufacture_stage_converts_nvidia_error_to_halt():
    """A hard LLM failure escapes run_manufacture as NvidiaError; manufacture_stage
    must convert it to PipelineHalt('manufacture', ...) so both entrypoints exit
    EXIT_MANUFACTURE with a message instead of crashing with a traceback."""
    from asc_pipeline.generation.llm.nvidia_client import NvidiaError
    from asc_pipeline.halt import PipelineHalt
    from asc_pipeline.input_validator import validate_input
    from asc_pipeline.orchestrator import manufacture_stage

    class BoomClient:
        async def generate(self, system_prompt, user_prompt, repair_feedback=None, temperature=None):
            raise NvidiaError("NVIDIA 500: Failed to generate completions")

    pi = validate_input({
        "app": {"bundle_id": "com.acme.photo", "sku": "ACME01",
                "primary_category": "PHOTO_AND_VIDEO", "version_string": "1.0.0",
                "copyright": "2026 Acme Inc.", "primary_locale": "en-US"},
        "concept": {"pitch": "fast photo editor"},
        "legal": {"uses_non_exempt_encryption": False,
                  "content_rights_declaration": "DOES_NOT_USE_THIRD_PARTY_CONTENT",
                  "dsa_trader_status_confirmed": True},
    })

    async def run():
        try:
            await manufacture_stage(BoomClient(), pi, max_attempts=3)
            assert False, "expected PipelineHalt"
        except PipelineHalt as e:
            assert e.stage == "manufacture"
            assert "LLM call failed" in e.reasons[0]

    asyncio.run(run())


def _agent(system_prompt):
    # Classify by the real prompt openings in generation/prompts.py: AGENT1_CONTENT
    # ("You are the developer who built this app…") and AGENT2_PRIVACY ("You map an
    # app's…"). Anything else is treated as the (pure-code) normalizer, so a
    # normalizer that regresses into an LLM call trips GoodClient's guard.
    if system_prompt.startswith("You are the developer who built this app"):
        return "content"
    if system_prompt.startswith("You map an app's"):
        return "privacy"
    return "normalizer"


class GoodClient:
    async def generate(self, system_prompt, user_prompt, repair_feedback=None, temperature=None):
        a = _agent(system_prompt)
        if a == "content":
            content = dict(CONTENT)
            # Honor the changelog contract: when the prompt supplies changes,
            # whatsNew is required, so a valid fake must fill it (a first release
            # with no changelog leaves it empty, as CONTENT does).
            if "Changes in this version" in user_prompt:
                content["whatsNew"] = "- updated the app"
            return json.dumps(content)
        if a == "privacy":
            return json.dumps({"dataTypes": []})
        # The Field Normalizer is deterministic code — reaching the model here
        # means it regressed back into being an agent.
        raise AssertionError(f"unexpected LLM call for {a!r}")


class MissingDescriptionClient(GoodClient):
    """Description absent on the first attempt; supplied once feedback arrives.

    Drives the repair loop through a field that genuinely NEEDS the model: an
    over-long name or subtitle is trimmed deterministically now, so neither can
    exercise the loop any more.
    """

    def __init__(self):
        self.calls = 0

    async def generate(self, system_prompt, user_prompt, repair_feedback=None, temperature=None):
        if _agent(system_prompt) == "content":
            self.calls += 1
            if repair_feedback is None:
                return json.dumps({**CONTENT, "description": ""})
            return json.dumps(CONTENT)
        return await super().generate(system_prompt, user_prompt, repair_feedback, temperature)


class NoDescriptionClient(GoodClient):
    async def generate(self, system_prompt, user_prompt, repair_feedback=None, temperature=None):
        if _agent(system_prompt) == "content":
            return json.dumps({**CONTENT, "description": ""})  # never fixed
        return await super().generate(system_prompt, user_prompt, repair_feedback, temperature)


def test_happy_path_builds_submission():
    out = asyncio.run(run_manufacture(GoodClient(), CONCEPT))
    assert out["findings"] == []
    s = out["submission"]
    assert s["listings"][0]["name"] == "Acme Photo"
    assert s["copyright"] == "(c) 2026 Acme Inc. All rights reserved."
    assert s["releaseType"] == "MANUAL"
    assert s["ageRating"]["violenceRealistic"] == "NONE"
    assert s["ageRating"]["gambling"] is False
    # No availability/price stated -> leave Apple's current setting alone.
    assert s["territories"] is None and s["pricePoint"] is None


def test_normalizer_never_calls_the_llm():
    """The Field Normalizer is pure code; only Agent-1 and Agent-2 hit the model."""
    seen = []

    class Counting(GoodClient):
        async def generate(self, system_prompt, user_prompt, repair_feedback=None, temperature=None):
            seen.append(_agent(system_prompt))
            return await super().generate(system_prompt, user_prompt, repair_feedback, temperature)

    out = asyncio.run(run_manufacture(Counting(), CONCEPT))
    assert out["submission"] is not None
    assert "normalizer" not in seen, f"normalizer must not reach the LLM; saw {seen}"


def test_release_availability_and_price_flow_from_input():
    """Fields wired through input.json reach the Submission unchanged."""
    concept = {**CONCEPT,
               "release": {"release_type": "SCHEDULED", "scheduled_release_date": "2099-01-01"},
               "availability": {"all_territories": False, "territories": ["USA", "GBR"]},
               "price": {"base_territory": "USA", "amount": "4.99", "currency": "USD"}}
    s = asyncio.run(run_manufacture(GoodClient(), concept))["submission"]
    assert s["releaseType"] == "SCHEDULED"
    assert s["scheduledReleaseDate"] == "2099-01-01"
    assert s["territories"] == ["GBR", "USA"]          # sorted, alpha-3
    assert s["pricePoint"] == {"baseTerritory": "USA", "amount": "4.99", "currency": "USD"}


def test_all_territories_becomes_the_all_sentinel():
    concept = {**CONCEPT, "availability": {"all_territories": True, "territories": []}}
    s = asyncio.run(run_manufacture(GoodClient(), concept))["submission"]
    assert s["territories"] == "ALL"


def test_copyright_without_year_uses_current_year():
    concept = {**CONCEPT, "copyright": "Acme Inc."}
    s = asyncio.run(run_manufacture(GoodClient(), concept))["submission"]
    assert s["copyright"] == f"(c) {_dt.date.today().year} Acme Inc. All rights reserved."


def test_future_copyright_year_halts_rather_than_being_corrected():
    """Apple rejects a future copyright year; the pipeline must report it, not fix it."""
    concept = {**CONCEPT, "copyright": f"{_dt.date.today().year + 1} Acme Inc."}
    out = asyncio.run(run_manufacture(GoodClient(), concept))
    assert out["submission"] is None
    assert any(f.code == "copyright_future" for f in out["findings"])


def test_already_formatted_copyright_is_not_doubled():
    concept = {**CONCEPT, "copyright": "(c) 2026 Acme Inc. All rights reserved."}
    s = asyncio.run(run_manufacture(GoodClient(), concept))["submission"]
    assert s["copyright"] == "(c) 2026 Acme Inc. All rights reserved."


def test_repair_loop_recovers():
    client = MissingDescriptionClient()
    out = asyncio.run(run_manufacture(client, CONCEPT, max_attempts=3))
    assert out["findings"] == []
    assert out["submission"]["listings"][0]["description"] == CONTENT["description"]
    assert client.calls == 2


def test_overlong_subtitle_is_trimmed_without_a_repair_attempt():
    """The 618.9-second bug, pinned.

    A live deploy produced "content.subtitle: 36 chars > 30 char limit" and paid a
    full regeneration of the entire 4000-character description to fix a 30-char
    field that was six over. The prompt had already told the model to aim for 26
    and it wrote 36 anyway — so the cap is enforced in code, not by asking.
    """
    over = "Track habits and build streaks daily"      # 36 chars, the real value
    assert len(over) > 30

    class LongSubtitleClient(GoodClient):
        def __init__(self):
            self.calls = 0

        async def generate(self, system_prompt, user_prompt, repair_feedback=None, temperature=None):
            if _agent(system_prompt) == "content":
                self.calls += 1
                assert repair_feedback is None, "a length overshoot must cost no repair round"
                return json.dumps({**CONTENT, "subtitle": over, "name": "Y" * 44})
            return await super().generate(system_prompt, user_prompt, repair_feedback, temperature)

    client = LongSubtitleClient()
    out = asyncio.run(run_manufacture(client, CONCEPT, max_attempts=3))
    assert out["findings"] == []
    assert client.calls == 1, f"took {client.calls} LLM calls, must take 1"
    listing = out["submission"]["listings"][0]
    assert len(listing["subtitle"]) <= 30
    assert listing["subtitle"] == "Track habits and build"      # cut at a word boundary
    # The name comes from the registered app_name anyway, but the trim keeps
    # Agent-1's own value legal for the fallback path.
    assert len(listing["name"]) <= 30


def test_trimming_never_invents_or_reorders_words():
    """A trim may only drop from the end — never rewrite. Otherwise a "fix" could
    quietly change what the listing claims."""
    from asc_pipeline.generation.content_generator import _fit_text_to_char_limit
    for text in ("Offline PDF scanner for teams",           # already fits
                 "Track habits and build streaks daily",    # word-boundary cut
                 "Supercalifragilisticexpialidocious x"):   # no boundary in range
        out = _fit_text_to_char_limit(text, 30)
        assert len(out) <= 30
        assert text.startswith(out.rstrip(" ,;:-")), f"{out!r} is not a prefix of {text!r}"


def test_repair_exhaustion_halts():
    out = asyncio.run(run_manufacture(NoDescriptionClient(), CONCEPT, max_attempts=3))
    assert out["submission"] is None
    assert any(f.code == "repair_exhausted" for f in out["findings"])


def test_overlong_keywords_are_trimmed_without_a_repair_attempt():
    """LLMs count UTF-8 bytes unreliably, so a single overlong `keywords` value
    must be fixed deterministically (dropping trailing terms) rather than
    burning a repair-loop attempt — the model never even sees a rejection."""
    long_keywords = ",".join(f"term{i}" for i in range(20))  # well over 100 bytes
    assert len(long_keywords.encode("utf-8")) > 100

    class LongKeywordsClient(GoodClient):
        def __init__(self):
            self.calls = 0

        async def generate(self, system_prompt, user_prompt, repair_feedback=None, temperature=None):
            if _agent(system_prompt) == "content":
                self.calls += 1
                assert repair_feedback is None, "must not need a repair round for this"
                return json.dumps({**CONTENT, "keywords": long_keywords})
            return await super().generate(system_prompt, user_prompt, repair_feedback, temperature)

    client = LongKeywordsClient()
    out = asyncio.run(run_manufacture(client, CONCEPT, max_attempts=3))
    assert out["findings"] == []
    assert client.calls == 1
    kw = out["submission"]["listings"][0]["keywords"]
    assert len(kw.encode("utf-8")) <= 100
    # trimmed from the trailing end, never truncated mid-term
    assert long_keywords.startswith(kw)
    assert all(term in long_keywords.split(",") for term in kw.split(","))


def test_name_redundant_keyword_is_stripped_not_halted_at_deploy():
    """Regression: Agent-1 produced name 'Offline QR Barcode Scanner' with a
    keyword 'offline'. That word-level redundancy was only caught by the deploy
    Output Validator (a human-halt), never by manufacture — so a 10-minute run
    dead-ended at the pre-push gate. Manufacture must now drop the redundant
    keyword deterministically so the submission is clean before deploy."""
    name = "Offline QR Barcode Scanner"
    keywords = "qrscanner,barcodescanner,offline,qrreader,scanhistory,noaccount,noads,privacy,fastscanner,qrcode"

    class RedundantKeywordClient(GoodClient):
        async def generate(self, system_prompt, user_prompt, repair_feedback=None, temperature=None):
            if _agent(system_prompt) == "content":
                assert repair_feedback is None, "must not burn a repair round for a mechanical fix"
                return json.dumps({**CONTENT, "name": name, "keywords": keywords})
            return await super().generate(system_prompt, user_prompt, repair_feedback, temperature)

    out = asyncio.run(run_manufacture(RedundantKeywordClient(), CONCEPT, max_attempts=3))
    assert out["findings"] == []
    kw = out["submission"]["listings"][0]["keywords"].split(",")
    assert "offline" not in kw                       # the name-redundant term is gone
    assert "qrscanner" in kw and "qrcode" in kw      # non-redundant terms are untouched

    # And the deploy-side Output Validator, the gate that used to halt, now passes.
    from asc_pipeline.validators.semantic import check_keyword_name_redundancy
    assert check_keyword_name_redundancy("k", name, out["submission"]["listings"][0]["keywords"]) == []


def test_agent1_bad_age_rating_enum_is_rejected():
    class BadAge(GoodClient):
        async def generate(self, system_prompt, user_prompt, repair_feedback=None, temperature=None):
            if _agent(system_prompt) == "content":
                bad = {**CONTENT, "ageRating": {**default_age_rating(), "gunsOrOtherWeapons": "MAYBE"}}
                return json.dumps(bad)
            return await super().generate(system_prompt, user_prompt, repair_feedback, temperature)

    out = asyncio.run(run_manufacture(BadAge(), CONCEPT, max_attempts=1))
    assert out["submission"] is None  # bad ageRating enum rejected, never shipped
    assert any(f.field == "agent1_content" and f.code == "repair_exhausted" for f in out["findings"])


def test_agent2_maps_privacy_names():
    concept = {**CONCEPT, "privacy": {"collects_data": True, "collected": [
        {"data": "email address", "purpose": "app functionality", "linked_to_user": True, "used_for_tracking": False},
    ]}}

    class PrivacyClient(GoodClient):
        async def generate(self, system_prompt, user_prompt, repair_feedback=None, temperature=None):
            if _agent(system_prompt) == "privacy":
                assert temperature == 0.0
                return json.dumps({"dataTypes": [
                    {"dataType": "Email Address", "linkedToIdentity": True,
                     "usedForTracking": False, "purposes": ["App Functionality"]}]})
            return await super().generate(system_prompt, user_prompt, repair_feedback, temperature)

    out = asyncio.run(run_manufacture(PrivacyClient(), concept))
    assert out["findings"] == []
    assert out["submission"]["privacyUsages"][0]["dataType"] == "Email Address"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")
