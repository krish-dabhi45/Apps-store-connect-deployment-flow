"""Offline tests for the ASO spur — Agent-4 (keyword harvest) and Agent-4a (writer).

No network: every App Store call goes through an httpx MockTransport, and the
graph tests drive a stub engine. The concurrency and cache tests are the ones
that matter for latency — they assert the two properties that turned a ~110s
serial harvest into a ~10s one, so a regression back to serial fails here rather
than in production wall clock.
"""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.generation.aso_keywords import (AsoEngine, _brand_token,
                                                  country_from_locale, opportunity)
from asc_pipeline.generation.aso_writer import (TITLE_SUFFIX_MAX_CHARS, _dedupe_against,
                                                _drop_unverified, _root, _snap_to_shortlist,
                                                _validate_aso, build_writer_user, compose_name,
                                                title_candidates)
from asc_pipeline.generation.graph import run_manufacture
from asc_pipeline.validators import limits
from asc_pipeline.validators.age_rating import default_age_rating

# Long enough to clear the description floor (a stub listing is no longer a
# passing Agent-1 generation) while keeping the same vocabulary the keyword
# harvest and _drop_unverified are exercised against.
DESC = ("A private mobile browser with a built in ad blocker and vpn. "
        "The private browser blocks trackers and the ad blocker speeds up pages.\n\n"
        "FEATURES\n"
        "- Blocks the scripts that follow you between sites\n"
        "- Routes traffic through a vpn you can leave on all day\n"
        "- Drops cookies and history when you close the last tab\n"
        "- Loads pages faster because it never fetches the junk\n"
        "- Keeps bookmarks on the handset, never on a server\n\n"
        "For anyone tired of being followed around the web by things they looked "
        "at once. Nothing is uploaded, nothing is sold, and there is no account "
        "to make. Open it, type, and read. The whole point is that it gets out of "
        "the way and leaves no trail behind on the device, or anywhere else at all.")

CONCEPT = {
    "bundle_id": "com.acme.browser", "sku": "ACME02", "versionString": "1.0.0",
    "copyright": "2026 Acme Inc.", "primaryCategory": "UTILITIES", "locale": "en-US",
    "app_name": "Acme", "pitch": "private browser",
}
CONTENT = {
    "name": "Acme Browser", "subtitle": "Stop the sites following you",
    "description": DESC,
    "keywords": "agent1,guessed,words",
    "promotionalText": "Turn it on and the trackers lose the thread. No account, "
                       "no sync, no upload - just a handset that quits leaking "
                       "where it has been.",
    "whatsNew": "",
    "reviewNotes": "No login required.", "ageRating": default_age_rating(),
}

# Three fixed competitors: every candidate search returns them, so every candidate
# clears the reverse-SERP overlap bar and the test exercises plumbing, not ranking.
_APPS = [
    {"trackId": 1, "trackName": "Private Browser Pro", "userRatingCount": 5000,
     "description": "private browser with ad blocker and tracker blocking",
     "trackViewUrl": "https://apps.apple.com/us/app/id1"},
    {"trackId": 2, "trackName": "Ad Blocker Browser", "userRatingCount": 900,
     "description": "block ads and trackers in a fast private browser",
     "trackViewUrl": "https://apps.apple.com/us/app/id2"},
    {"trackId": 3, "trackName": "VPN Secure Browser", "userRatingCount": 120,
     "description": "vpn and private browsing with an ad blocker",
     "trackViewUrl": "https://apps.apple.com/us/app/id3"},
]
_PAGE = ('<script id="serialized-server-data" type="application/json">'
         '[{"subtitle":"Fast private browsing"}]</script>')


class Recorder:
    """MockTransport handler that records every request and the peak number of
    them in flight at once."""

    # 1ms default: enough to force a real await point (so concurrency is observable)
    # without charging every one of the ~180 requests a harvest makes. Tests that
    # actually measure timing set their own delay.
    def __init__(self, delay: float = 0.0):
        self.delay = delay
        self.urls: list[str] = []
        self.inflight = 0
        self.peak = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        self.inflight += 1
        self.peak = max(self.peak, self.inflight)
        try:
            await asyncio.sleep(self.delay or 0.001)
            host, path = request.url.host, request.url.path
            if "MZSearchHints" in path:
                term = request.url.params.get("term", "x")
                body = "".join(f"<string>{term} {s}</string>"
                               for s in ("pro", "free", "app", "fast", "safe", "lite"))
                return httpx.Response(200, text=f"<dict>{body}</dict>")
            if host == "itunes.apple.com":
                return httpx.Response(200, json={"resultCount": len(_APPS), "results": _APPS})
            return httpx.Response(200, text=_PAGE)
        finally:
            self.inflight -= 1


def _engine(rec: Recorder, **kw) -> AsoEngine:
    kw.setdefault("cache_dir", Path(tempfile.mkdtemp()) / "aso")
    kw.setdefault("seed_llm", False)
    return AsoEngine(transport=httpx.MockTransport(rec), **kw)


# ---- Agent-4: the harvest -------------------------------------------------

def test_harvest_returns_scored_verified_rows():
    rec = Recorder()
    rows = asyncio.run(_engine(rec).keywords(DESC, "en-US"))
    assert rows, "no keyword survived reverse-SERP against a niche that matches every term"
    for r in rows:
        assert set(r) >= {"kw", "popularity", "difficulty", "tier", "reach", "src", "opportunity"}
        assert r["reach"] >= 1                       # verified against the niche, not guessed
        assert 1 <= r["popularity"] <= 100
    assert rows == sorted(rows, key=lambda r: (-r["opportunity"], -r["popularity"], r["difficulty"]))


def test_harvest_runs_requests_concurrently():
    """The whole latency case. The reference implementation was one request at a
    time behind a 0.5s throttle; this must keep several in flight and never
    exceed the configured ceiling."""
    rec = Recorder(delay=0.02)
    asyncio.run(_engine(rec, concurrency=8).keywords(DESC, "en-US"))
    assert len(rec.urls) > 20, "harvest did not actually run"
    assert rec.peak > 1, "requests were serialised — the concurrency win is gone"
    assert rec.peak <= 8, f"exceeded the concurrency ceiling ({rec.peak} in flight)"


def test_concurrency_ceiling_is_honoured():
    rec = Recorder(delay=0.02)
    asyncio.run(_engine(rec, concurrency=2).keywords(DESC, "en-US"))
    assert rec.peak <= 2


def test_cache_hit_does_zero_http():
    rec = Recorder()
    cache = Path(tempfile.mkdtemp()) / "aso"
    eng = _engine(rec, cache_dir=cache)
    first = asyncio.run(eng.keywords(DESC, "en-US"))
    n = len(rec.urls)
    assert n > 0
    second = asyncio.run(eng.keywords(DESC, "en-US"))
    assert second == first
    assert len(rec.urls) == n, "a cache hit still hit the network"


def test_cache_key_changes_with_the_description():
    rec = Recorder()
    eng = _engine(rec, cache_dir=Path(tempfile.mkdtemp()) / "aso")
    asyncio.run(eng.keywords(DESC, "en-US"))
    n = len(rec.urls)
    asyncio.run(eng.keywords(DESC + " Now with dark mode.", "en-US"))
    assert len(rec.urls) > n, "a different description served a stale cached harvest"


def test_timeout_falls_back_to_empty_instead_of_hanging_manufacture():
    rec = Recorder(delay=0.4)
    rows = asyncio.run(_engine(rec, timeout_seconds=0.5, concurrency=1).keywords(DESC, "en-US"))
    assert rows == []          # deadline hit -> Agent-1's keywords ship, no halt


def test_transport_failure_falls_back_to_empty():
    async def boom(request):
        raise httpx.ConnectError("no route to host")

    eng = AsoEngine(transport=httpx.MockTransport(boom), seed_llm=False,
                    cache_dir=Path(tempfile.mkdtemp()) / "aso")
    assert asyncio.run(eng.keywords(DESC, "en-US")) == []


def test_country_from_locale():
    assert country_from_locale("en-US") == "us"
    assert country_from_locale("en-GB") == "gb"
    assert country_from_locale("de-DE") == "de"
    assert country_from_locale("fr-FR") == "us"      # no storefront id -> default
    assert country_from_locale("") == "us"


# ---- Agent-4a: the writer -------------------------------------------------

def test_compose_name_never_sacrifices_the_brand():
    assert compose_name("Acme", "Private Browser") == "Acme: Private Browser"
    # 30-char cap: the suffix is trimmed at a word boundary, the brand is not.
    long = compose_name("Acme Browser", "Private Ad Blocker VPN")
    assert len(long) <= limits.NAME_MAX_CHARS and long.startswith("Acme Browser")
    # No usable room -> brand alone, never a mangled join.
    assert compose_name("Acme Private Browser App", "Ad Blocker") == "Acme Private Browser App"
    assert compose_name("Acme", "") == "Acme"


def test_unverified_keywords_are_dropped_not_repaired():
    rows = [{"kw": "ad blocker"}, {"kw": "vpn browser"}]
    out = _drop_unverified("ad,blocker,vpn,crypto wallet,dating", rows, DESC)
    assert "crypto wallet" not in out and "dating" not in out
    assert "ad" in out.split(",") and "vpn" in out.split(",")
    # Never hands back an empty field: if nothing survives, keep the original.
    assert _drop_unverified("crypto,casino", rows, "") == "crypto,casino"


def test_dedupe_drops_keywords_already_in_title_or_subtitle():
    # "browser" is in the name, "blocker" is in the subtitle; both go. Stemmed, so
    # "tracker" is dropped against a subtitle that says "trackers".
    out = _dedupe_against("browser,blocker,tracker,vpn", "Acme: Private Browser",
                          "Ad blocker and trackers")
    assert out == "vpn"


def test_dedupe_keeps_original_when_everything_collides():
    # An empty keyword field is never handed back — the byte-fit/top-up steps run on
    # the original instead.
    assert _dedupe_against("browser,private", "Acme Private Browser", "") == "browser,private"


def test_root_collapses_inflections_but_keeps_distinct_words():
    # Apple stems the keyword field: these grammatical forms are ONE query.
    assert _root("browse") == _root("browser") == _root("browsing")
    assert _root("track") == _root("tracker") == _root("tracking")
    assert _root("block") == _root("blocker") == _root("blocking")
    # Genuinely different words must not collapse.
    assert _root("private") != _root("privacy")
    assert _root("photo") != _root("phone")


def test_keyword_field_drops_morphological_duplicates():
    # The real defect: browse/browser/browsing are three slots on one stemmed query.
    # Only the first survives; distinct roots (proxy) stay.
    assert _dedupe_against("browse,browser,browsing,proxy", "Brand", "") == "browse,proxy"
    # Collapse happens against the title/subtitle too: a title "Browser" kills the
    # keyword "browsing".
    assert _dedupe_against("browsing,vpn", "Acme: Browser", "") == "vpn"


def test_subtitle_repeating_a_title_word_is_a_repair_finding():
    _data, findings = _validate_aso(
        {"titleSuffix": "Habit Tracker", "subtitle": "Daily habit streaks", "keywords": "goal"},
        app_name="Acme")
    assert any(f.code == "field_overlap" for f in findings)   # "habit" is in the title
    # A subtitle with no shared word passes.
    _d2, ok = _validate_aso(
        {"titleSuffix": "Habit Tracker", "subtitle": "Daily streaks and goals", "keywords": "routine"},
        app_name="Acme")
    assert not any(f.code == "field_overlap" for f in ok)


# ---- The spur inside the graph --------------------------------------------

class StubEngine:
    def __init__(self, rows):
        self.rows = rows
        self.seen = None

    async def keywords(self, description, locale="en-US", llm=None):
        self.seen = description
        return self.rows


def _client(aso_json):
    class Client:
        async def generate(self, system_prompt, user_prompt, repair_feedback=None, temperature=None):
            if system_prompt.startswith("You are the developer who built this app"):
                return json.dumps(CONTENT)
            if system_prompt.startswith("You map an app's"):
                return json.dumps({"dataTypes": []})
            if system_prompt.startswith("You are an App Store Optimization specialist"):
                return aso_json(user_prompt)
            raise AssertionError(f"unexpected LLM call: {system_prompt[:40]!r}")
    return Client()


def _row(kw, pop, diff, src="supply"):
    w = len(kw.split())
    return {"kw": kw, "popularity": pop, "difficulty": diff, "words": w, "reach": 3,
            "titles": 2, "src": src, "opportunity": opportunity(pop, diff, w),
            "tier": "EASY" if diff < 20000 else "MED" if diff < 200000 else "HARD"}


ROWS = sorted([_row("ad blocker", 62, 900), _row("private browser", 55, 5000, "demand"),
               _row("vpn", 40, 120)], key=lambda r: -r["opportunity"])


def test_writer_overrides_exactly_the_three_ranked_fields():
    engine = StubEngine(ROWS)
    out = asyncio.run(run_manufacture(
        _client(lambda u: json.dumps({"titleSuffix": "Private Browser",
                                      "subtitle": "Ad blocker and VPN",
                                      "keywords": "blocker,vpn,tracker"})),
        CONCEPT, aso=engine))
    assert out["findings"] == []
    listing = out["submission"]["listings"][0]
    assert engine.seen == DESC                       # Agent-1's description is the input
    assert listing["name"] == "Acme: Private Browser"
    assert listing["subtitle"] == "Ad blocker and VPN"
    # "blocker" and "vpn" are dropped: both are already in the subtitle, and Apple
    # indexes name+subtitle+keywords together, so repeating them wastes a slot.
    # "tracker" (a description feature) is the only word not already covered.
    assert listing["keywords"] == "tracker"
    # Everything else is still Agent-1's.
    assert listing["description"] == DESC
    assert listing["promotionalText"] == CONTENT["promotionalText"]


def test_writer_sees_the_ranked_table():
    seen = {}

    def aso(user_prompt):
        seen["prompt"] = user_prompt
        return json.dumps({"titleSuffix": "", "subtitle": "Ad blocker and VPN",
                           "keywords": "blocker,vpn"})

    asyncio.run(run_manufacture(_client(aso), CONCEPT, aso=StubEngine(ROWS)))
    assert "KEYWORDS (ranked best first" in seen["prompt"]
    assert "ad blocker" in seen["prompt"]
    assert "Acme" in seen["prompt"]                  # brand named so it is not repeated
    # Scores are deliberately absent: ranking is arithmetic already done in code,
    # and showing it invites a reasoning model to re-derive the given answer.
    assert "opportunity" not in seen["prompt"] and "difficulty" not in seen["prompt"]


def test_empty_harvest_keeps_agent1_fields_and_never_halts():
    out = asyncio.run(run_manufacture(
        _client(lambda u: (_ for _ in ()).throw(AssertionError("writer must not run"))),
        CONCEPT, aso=StubEngine([])))
    assert out["findings"] == []
    listing = out["submission"]["listings"][0]
    assert listing["name"] == "Acme"                 # concept app_name, as before Agent-4
    assert listing["subtitle"] == CONTENT["subtitle"]
    assert listing["keywords"] == "agent1,guessed,words"


def test_writer_repair_exhaustion_degrades_instead_of_halting():
    """Agent-1's fields already passed the same validators, so a failed
    optimisation must ship them rather than dead-end the deploy."""
    out = asyncio.run(run_manufacture(
        _client(lambda u: json.dumps({"titleSuffix": "x" * 40, "subtitle": "y" * 40,
                                      "keywords": ""})),
        CONCEPT, aso=StubEngine(ROWS), max_attempts=2))
    assert out["submission"] is not None, "a failed ASO write halted the run"
    assert out["findings"] == []
    assert out["submission"]["listings"][0]["subtitle"] == CONTENT["subtitle"]


def test_writer_output_is_fitted_to_apples_caps():
    long_kw = ",".join(["blocker", "tracker", "browser", "privacy", "secure", "shield",
                        "private", "adblock", "browsing", "protect", "encrypt", "anonymous",
                        "incognito", "firewall", "guard"])
    rows = ROWS + [{"kw": k, "popularity": 10, "difficulty": 1, "tier": "EASY",
                    "reach": 1, "titles": 0, "words": 1, "src": "supply"}
                   for k in long_kw.split(",")]
    out = asyncio.run(run_manufacture(
        _client(lambda u: json.dumps({"titleSuffix": "Private Browser",
                                      "subtitle": "Ad blocker and VPN", "keywords": long_kw})),
        CONCEPT, aso=StubEngine(rows)))
    kws = out["submission"]["listings"][0]["keywords"]
    assert len(kws.encode("utf-8")) <= limits.KEYWORDS_MAX_BYTES
    # "browser" is a word of the composed name "Acme: Private Browser" — Apple already
    # indexes the name, so it must not also spend keyword budget.
    assert "browser" not in kws.split(",")


def test_aso_disabled_leaves_the_old_path_untouched():
    """aso=None must not reach the model or change a single field."""
    out = asyncio.run(run_manufacture(
        _client(lambda u: (_ for _ in ()).throw(AssertionError("ASO ran while disabled"))),
        CONCEPT))
    listing = out["submission"]["listings"][0]
    assert (listing["name"], listing["subtitle"], listing["keywords"]) == (
        "Acme", CONTENT["subtitle"], CONTENT["keywords"])


# ---- seeding: the path production actually runs (ASO_SEED_LLM=1) ----------

class SeedLLM:
    """Fake of the graph's own LLMClient, for _seeds_llm."""

    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    async def generate(self, system_prompt, user_prompt, repair_feedback=None, temperature=None):
        self.calls.append((system_prompt, user_prompt, temperature))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def test_llm_seeding_is_used_and_autocomplete_validated():
    rec = Recorder()
    llm = SeedLLM('["private browser", "ad blocker", "vpn"]')
    eng = _engine(rec, seed_llm=True)
    seeds = asyncio.run(eng.seeds_for(DESC, "us", llm))
    assert seeds == ["private browser", "ad blocker", "vpn"]
    assert len(llm.calls) == 1
    system, user, temp = llm.calls[0]
    assert system.startswith("You are an App Store Optimization expert")
    assert DESC in user and temp == 0.2
    # Every phrase was checked against autocomplete before being accepted.
    assert sum("MZSearchHints" in u for u in rec.urls) == 3


def test_llm_seeds_that_apple_does_not_autocomplete_are_rejected():
    async def picky(request):
        if "MZSearchHints" in request.url.path:
            term = request.url.params.get("term", "")
            n = 6 if term == "ad blocker" else 0      # only one phrase is a real query
            body = "".join(f"<string>{term} {i}</string>" for i in range(n))
            return httpx.Response(200, text=f"<dict>{body}</dict>")
        return httpx.Response(200, json={"results": _APPS})

    eng = AsoEngine(transport=httpx.MockTransport(picky), seed_llm=True,
                    cache_dir=Path(tempfile.mkdtemp()) / "aso")
    seeds = asyncio.run(eng.seeds_for(DESC, "us", SeedLLM('["ad blocker", "nonsense phrase"]')))
    assert seeds == ["ad blocker"]


def test_llm_seeding_failure_falls_back_to_the_heuristic_seeder():
    rec = Recorder()
    eng = _engine(rec, seed_llm=True)
    seeds = asyncio.run(eng.seeds_for(DESC, "us", SeedLLM(RuntimeError("key pool exhausted"))))
    assert seeds, "an LLM failure left the harvest with no seeds instead of degrading"


def test_llm_non_json_reply_falls_back_to_the_heuristic_seeder():
    rec = Recorder()
    eng = _engine(rec, seed_llm=True)
    seeds = asyncio.run(eng.seeds_for(DESC, "us", SeedLLM("I think you should try: browsers!")))
    assert seeds


def test_harvest_uses_the_llm_seeds_end_to_end():
    rec = Recorder()
    llm = SeedLLM('["private browser", "ad blocker"]')
    rows = asyncio.run(_engine(rec, seed_llm=True).keywords(DESC, "en-US", llm))
    assert rows and len(llm.calls) == 1
    assert any("term=private%20browser" in u for u in rec.urls), \
        "the LLM's seeds never reached the SERP search"


def test_seed_llm_disabled_never_calls_the_model():
    llm = SeedLLM('["should not be used"]')
    asyncio.run(_engine(Recorder(), seed_llm=False).keywords(DESC, "en-US", llm))
    assert llm.calls == []


# ---- competitor brands ----------------------------------------------------

def test_brand_token_reads_the_brand_out_of_a_store_title():
    assert _brand_token("Opera: AI browser with VPN") == "opera"
    assert _brand_token("UC Browser | VPN") == "uc"
    assert _brand_token("Aloha Private Browser + VPN") == "aloha"
    assert _brand_token("") == ""


def test_competitor_brand_keywords_are_dropped():
    """Ranking on someone else's trademark is a takedown risk. A candidate carrying
    a competitor's brand word is dropped unless that word is our own."""
    async def branded(request):
        if "MZSearchHints" in request.url.path:
            # Autocomplete offers a branded long-tail query for every prefix.
            return httpx.Response(200, text="<dict><string>zylo browser vpn</string>"
                                            "<string>fast private browser</string></dict>")
        if request.url.host == "itunes.apple.com":
            return httpx.Response(200, json={"results": _APPS + [
                {"trackId": 9, "trackName": "Zylo: Secure Browser", "userRatingCount": 40000,
                 "description": "secure browsing", "trackViewUrl": "https://apps.apple.com/us/app/id9"}]})
        return httpx.Response(200, text=_PAGE)

    eng = AsoEngine(transport=httpx.MockTransport(branded), seed_llm=False,
                    cache_dir=Path(tempfile.mkdtemp()) / "aso")
    rows = asyncio.run(eng.keywords(DESC, "en-US"))
    kws = [r["kw"] for r in rows]
    assert not any("zylo" in k for k in kws), f"competitor brand survived: {kws}"
    # ...but our own words, which are also brand-position words of competitors
    # ("Private Browser Pro"), must NOT be collateral damage.
    assert any("private" in k for k in kws)


# ---- retries, TTL, and the seeds-only entrypoint --------------------------

def test_403_is_retried_then_gives_up_without_raising():
    calls = {"n": 0}

    async def flaky(request):
        calls["n"] += 1
        if "MZSearchHints" in request.url.path and calls["n"] % 2 == 1:
            return httpx.Response(403, text="banned")
        if "MZSearchHints" in request.url.path:
            return httpx.Response(200, text="<dict><string>private browser app</string>"
                                            "<string>ad blocker app</string>"
                                            "<string>vpn app</string>"
                                            "<string>secure browser</string>"
                                            "<string>fast browser</string>"
                                            "<string>web blocker</string></dict>")
        if request.url.host == "itunes.apple.com":
            return httpx.Response(200, json={"results": _APPS})
        return httpx.Response(200, text=_PAGE)

    eng = AsoEngine(transport=httpx.MockTransport(flaky), seed_llm=False, concurrency=4,
                    anchors=1, cap=6, cache_dir=Path(tempfile.mkdtemp()) / "aso")
    rows = asyncio.run(eng.keywords(DESC, "en-US"))
    assert calls["n"] > 0                      # a 403 was seen and retried, not raised
    assert isinstance(rows, list)              # and it degraded to a list either way


def test_expired_cache_entry_is_refetched():
    rec = Recorder()
    cache = Path(tempfile.mkdtemp()) / "aso"
    asyncio.run(_engine(rec, cache_dir=cache).keywords(DESC, "en-US"))
    n = len(rec.urls)
    expired = AsoEngine(transport=httpx.MockTransport(rec), seed_llm=False,
                        cache_dir=cache, cache_ttl_seconds=0)
    asyncio.run(expired.keywords(DESC, "en-US"))
    assert len(rec.urls) > n, "a stale cache entry was served past its TTL"


def test_harvest_seeds_skips_seed_derivation():
    """The tools/aso_rank.py entrypoint. With explicit seeds the ONLY autocomplete
    calls are the alphabet expansion — 2 seeds x (the bare seed + 26 letters) — so a
    seed-derivation pass sneaking back in shows up as extra hint calls."""
    rec = Recorder()
    rows = asyncio.run(_engine(rec).harvest_seeds(["ad blocker", "private browser"], "us"))
    assert rows
    hints = [u for u in rec.urls if "MZSearchHints" in u]
    assert len(hints) == 2 * 27, f"expected 54 autocomplete calls, got {len(hints)}"
    assert all("ad%20blocker" in u or "private%20browser" in u for u in hints)


# ---- writer validation contract -------------------------------------------

def test_validate_aso_rejects_every_shape_the_writer_must_not_emit():
    assert _validate_aso(["not", "an", "object"])[1]
    assert _validate_aso({})[1]
    assert _validate_aso({"titleSuffix": "a", "subtitle": "b"})[1]          # keywords missing
    assert _validate_aso({"titleSuffix": "a", "subtitle": "", "keywords": "k"})[1]
    assert _validate_aso({"titleSuffix": "a", "subtitle": "b", "keywords": ""})[1]
    assert _validate_aso({"titleSuffix": "x" * (TITLE_SUFFIX_MAX_CHARS + 1),
                          "subtitle": "b", "keywords": "k"})[1]
    assert _validate_aso({"titleSuffix": "a", "subtitle": "y" * 31, "keywords": "k"})[1]
    # An EMPTY titleSuffix is legal — no term was worth the title slot.
    ok, findings = _validate_aso({"titleSuffix": "", "subtitle": "Ad blocker and VPN",
                                  "keywords": "vpn"})
    assert findings == [] and ok["titleSuffix"] == ""


def test_multibyte_keywords_respect_the_byte_cap_not_the_char_count():
    """Apple's keyword limit is 100 UTF-8 BYTES. Accented terms cost 2 bytes a
    character, which is exactly where an LLM's own counting fails."""
    terms = ["café", "trés", "señor", "über", "naïve", "résumé", "piñata", "crème",
             "fiancé", "jalapeño", "smörgås", "façade", "kürbis", "año", "mañana"]
    rows = [{"kw": t, "popularity": 10, "difficulty": 1, "tier": "EASY",
             "reach": 1, "titles": 0, "words": 1, "src": "supply"} for t in terms]
    out = asyncio.run(run_manufacture(
        _client(lambda u: json.dumps({"titleSuffix": "", "subtitle": "Café notes and more",
                                      "keywords": ",".join(terms)})),
        CONCEPT, aso=StubEngine(rows)))
    kws = out["submission"]["listings"][0]["keywords"]
    assert len(kws.encode("utf-8")) <= limits.KEYWORDS_MAX_BYTES
    assert len(kws) < len(",".join(terms))     # terms were actually dropped, not mangled
    assert all(t in terms for t in kws.split(","))   # dropped whole terms, never truncated one


# ---- config -> engine wiring ----------------------------------------------

def test_build_aso_engine_maps_every_config_knob():
    from asc_pipeline.config import Config
    from asc_pipeline.orchestrator import build_aso_engine

    cfg = Config(asc_key_id="K", asc_issuer_id="I", asc_p8_path="k.p8",
                 nvidia_api_keys=["x"], aso_enabled=True, aso_concurrency=5,
                 aso_timeout_seconds=12.0, aso_cap=7, aso_apps_per_seed=9,
                 aso_anchors=2, aso_subtitle_apps=4, aso_seed_llm=False,
                 aso_cache_dir="/tmp/x", aso_cache_ttl_hours=3)
    eng = build_aso_engine(cfg)
    assert (eng.concurrency, eng.timeout_seconds, eng.cap) == (5, 12.0, 7)
    assert (eng.apps_per_seed, eng.anchors, eng.subtitle_apps) == (9, 2, 4)
    assert eng.seed_llm is False
    assert str(eng.cache_dir) == "/tmp/x" and eng.cache_ttl_seconds == 3 * 3600


def test_aso_disabled_in_config_yields_no_engine():
    from asc_pipeline.config import Config
    from asc_pipeline.orchestrator import build_aso_engine
    cfg = Config(asc_key_id="K", asc_issuer_id="I", asc_p8_path="k.p8",
                 nvidia_api_keys=["x"], aso_enabled=False)
    assert build_aso_engine(cfg) is None


def test_env_defaults_enable_aso_but_not_the_llm_seeder():
    """ASO_ENABLED defaults on so a stock .env runs the spur; ASO_SEED_LLM defaults
    OFF because that call is one full generation on manufacture's critical path
    (164s and 594s measured on step-3.7-flash). If either flips, the README and
    CONFIGURATION.md are wrong."""
    from asc_pipeline.config import Config
    cfg = Config(asc_key_id="K", asc_issuer_id="I", asc_p8_path="k.p8", nvidia_api_keys=["x"])
    assert cfg.aso_enabled is True
    assert cfg.aso_seed_llm is False
    assert cfg.aso_concurrency == 8 and cfg.aso_timeout_seconds == 45.0


def test_llm_seed_call_is_not_governed_by_the_aso_deadline():
    """The bug an end-to-end dry run caught and no mock did: with the seed call
    INSIDE the deadline, a 45s ASO budget policed a 164-594s reasoning-model
    generation, so the spur timed out on every run and silently produced nothing.
    A seed call slower than the entire deadline must still yield keywords."""
    rec = Recorder()

    class SlowLLM:
        async def generate(self, system_prompt, user_prompt, repair_feedback=None,
                           temperature=None):
            await asyncio.sleep(1.0)            # 2x the deadline below
            return '["private browser", "ad blocker"]'

    # 0.5s comfortably covers the mocked harvest (~0.15s) and is half the seed call.
    rows = asyncio.run(_engine(rec, seed_llm=True, timeout_seconds=0.5)
                       .keywords(DESC, "en-US", SlowLLM()))
    assert rows, "the LLM seed call was charged against the ASO deadline again"


def test_the_deadline_still_bounds_every_app_store_request():
    """The other half of that split: the heuristic seeder's own autocomplete calls
    are App Store HTTP and must stay INSIDE the deadline, or a slow Apple endpoint
    stalls manufacture with no ceiling at all."""
    rec = Recorder(delay=0.4)
    rows = asyncio.run(_engine(rec, seed_llm=False, timeout_seconds=0.3, concurrency=1)
                       .keywords(DESC, "en-US"))
    assert rows == []
    assert len(rec.urls) < 10, "the seeder ran unbounded past the deadline"


# ---- title slot: the highest-weighted field, decided by arithmetic -------

def test_opportunity_prefers_reachable_terms_over_merely_popular_ones():
    """Raw popularity sends the title to an unwinnable head term. A term with two
    thirds the searches and a twentieth of the competition must outrank it."""
    unwinnable = opportunity(66, 921_709, 1)      # "browsing" on a live harvest
    reachable = opportunity(70, 49_026, 1)        # "private" on the same harvest
    assert reachable > unwinnable
    # ...but opportunity is not just "whatever is easiest": a tiny-demand term does
    # not beat a strong one merely by being uncontested.
    assert opportunity(70, 49_026, 1) > opportunity(31, 513, 3)


def test_opportunity_prefers_two_word_phrases_for_the_title_slot():
    """A 2-word phrase ranks for itself and for its words; a bare generic word is
    ultra-competitive and a 3-word tail eats the whole 26-char suffix."""
    assert opportunity(50, 10_000, 2) > opportunity(50, 10_000, 1)
    assert opportunity(50, 10_000, 2) > opportunity(50, 10_000, 3)


def test_title_shortlist_excludes_words_the_brand_already_ranks_for():
    """Apple indexes the name, so "Acme Browser: Browser" spends the heaviest field
    on a word it already has."""
    rows = sorted([_row("browser", 80, 1000), _row("web browser", 60, 5000),
                   _row("ad blocker", 55, 900)], key=lambda r: -r["opportunity"])
    picks = [r["kw"] for r in title_candidates(rows, "Acme Browser")]
    assert "browser" not in picks
    assert "web browser" in picks and "ad blocker" in picks


def test_title_shortlist_drops_terms_that_cannot_fit_the_suffix():
    long = "a" * (TITLE_SUFFIX_MAX_CHARS + 1)
    rows = [_row(long, 90, 100), _row("vpn", 40, 120)]
    assert [r["kw"] for r in title_candidates(rows, "Acme")] == ["vpn"]


def test_writer_prompt_carries_the_shortlist_not_just_the_table():
    prompt = build_writer_user(DESC, ROWS, "Acme")
    assert "TITLE CANDIDATES" in prompt
    assert "1. " + ROWS[0]["kw"] in prompt


def test_writer_prompt_stays_small_for_a_reasoning_model():
    """A live run spent 843s producing ~150 characters of JSON from a 30-row numeric
    table plus the full 4000-char description. Prompt size IS the latency here."""
    from asc_pipeline.generation.prompts import ASO_WRITER
    long_desc = "This app does a thing. " * 400          # ~9000 chars
    rows = [_row(f"term{i} phrase", 50, 1000) for i in range(60)]
    prompt = build_writer_user(long_desc, rows, "Acme")
    assert len(prompt) < 2000, f"writer user prompt is {len(prompt)} chars"
    assert len(ASO_WRITER) < 1600
    assert "term40" not in prompt                        # tail rows are noise, not sent
    assert len(long_desc) > 8000 and long_desc[:200] in prompt   # gist kept, bulk dropped


def test_gist_cuts_on_a_sentence_boundary():
    from asc_pipeline.generation.aso_writer import _gist
    text = "First sentence here. " * 60
    g = _gist(text)
    assert g.endswith("...") and len(g) < 450
    assert g.count("First sentence here.") >= 15
    # A short description is passed through untouched, never given a false ellipsis.
    assert _gist("Short one.") == "Short one."


def test_offlist_title_is_snapped_back_without_a_repair_round_trip():
    """The model does not get to invent a title term. Enforcing this through the
    repair loop would cost a full extra generation — minutes on a reasoning model —
    to fix a choice the ranking already made."""
    top = ROWS[0]["kw"]
    assert _snap_to_shortlist("Crypto Wallet", ROWS, "Acme") == top.title()
    # A plural variant of a listed term is a spelling fix, not an invention.
    assert _snap_to_shortlist(top + "s", ROWS, "Acme") == top.title()
    # Casing stays the model's when the words match: it renders "VPN" and "AI"
    # correctly and forcing .title() here would ship "Vpn".
    assert _snap_to_shortlist(top.upper(), ROWS, "Acme").lower() == top
    # An exact lowercase match is still title-cased: the shortlist holds search
    # terms, and "Acme: ad blocker" reads as a bug in the store.
    assert _snap_to_shortlist(top, ROWS, "Acme") == top.title()
    # Declining the slot is legal and must survive.
    assert _snap_to_shortlist("", ROWS, "Acme") == ""
    # No candidates at all -> no suffix, never a fabricated one.
    assert _snap_to_shortlist("anything", [], "Acme") == ""


def test_hallucinated_title_reaches_the_listing_as_a_shortlisted_term():
    out = asyncio.run(run_manufacture(
        _client(lambda u: json.dumps({"titleSuffix": "Crypto Casino Slots",
                                      "subtitle": "Ad blocker and VPN",
                                      "keywords": "blocker,vpn"})),
        CONCEPT, aso=StubEngine(ROWS)))
    name = out["submission"]["listings"][0]["name"]
    assert "Crypto" not in name
    assert name == "Acme: " + ROWS[0]["kw"].title()


# ---- relevance gate: autocomplete noise never reaches verification -------

def test_autocomplete_noise_is_dropped_before_it_costs_a_search():
    """Alphabet expansion returns real queries and junk in the same breath, and
    reverse-SERP cannot separate them — both return the same niche apps. The
    modifier word is the discriminator: a real one is vocabulary the niche uses."""
    async def noisy(request):
        if "MZSearchHints" in request.url.path:
            return httpx.Response(200, text="<dict>"
                                            "<string>private browser vpn</string>"
                                            "<string>private browser dip</string>"
                                            "<string>private browser deluxe</string>"
                                            "<string>fast private browser</string>"
                                            "<string>ad blocker browser</string>"
                                            "<string>private browser app</string></dict>")
        if request.url.host == "itunes.apple.com":
            return httpx.Response(200, json={"results": _APPS})
        return httpx.Response(200, text=_PAGE)

    rec = Recorder()

    async def counting(request):
        rec.urls.append(str(request.url))
        return await noisy(request)

    eng = AsoEngine(transport=httpx.MockTransport(counting), seed_llm=False,
                    cache_dir=Path(tempfile.mkdtemp()) / "aso")
    rows = asyncio.run(eng.keywords(DESC, "en-US"))
    kws = [r["kw"] for r in rows]
    assert not any("dip" in k or "deluxe" in k for k in kws), f"noise survived: {kws}"
    # "vpn" is in the description and the competitor titles, so it is real vocabulary.
    assert any("vpn" in k for k in kws)
    # And the junk never cost a reverse-SERP search.
    searches = [u for u in rec.urls if "itunes.apple.com/search" in u]
    assert not any("dip" in u or "deluxe" in u for u in searches)


def test_generic_word_leading_a_title_is_not_treated_as_a_brand():
    """Half the apps in a niche lead their title with the niche's head word
    ("Scanner App: PDF Docs"), which puts a GENERIC word in brand position. A
    real brand appears only in the titles it leads; a generic word also shows up
    mid-title in other apps — that difference must decide, or the head word of
    the whole niche gets blacklisted as a trademark (live: 'scanner', and with it
    'document scanner', for a document-scanner app)."""
    apps = _APPS + [
        {"trackId": 7, "trackName": "Shield: Private Browser", "userRatingCount": 800,
         "description": "browse with a shield", "trackViewUrl": "https://apps.apple.com/us/app/id7"},
        {"trackId": 8, "trackName": "Browser Shield Pro", "userRatingCount": 700,
         "description": "a shield for your browsing", "trackViewUrl": "https://apps.apple.com/us/app/id8"},
        {"trackId": 9, "trackName": "Zylo: Secure Browser", "userRatingCount": 40000,
         "description": "secure browsing", "trackViewUrl": "https://apps.apple.com/us/app/id9"},
    ]

    async def handler(request):
        if "MZSearchHints" in request.url.path:
            term = request.url.params.get("term", "x")
            body = "".join(f"<string>{term} {s}</string>" for s in ("pro", "free", "app"))
            return httpx.Response(200, text=f"<dict>{body}</dict>")
        if request.url.host == "itunes.apple.com":
            return httpx.Response(200, json={"results": apps})
        return httpx.Response(200, text=_PAGE)

    eng = AsoEngine(transport=httpx.MockTransport(handler), seed_llm=False,
                    cache_dir=Path(tempfile.mkdtemp()) / "aso")
    rows = asyncio.run(eng.keywords(DESC, "en-US"))
    kws = [r["kw"] for r in rows]
    # "shield" leads one title but also sits mid-title in another -> generic, kept.
    assert any("shield" in k for k in kws), f"generic head word was blacklisted: {kws}"
    # "zylo" appears only in the title it leads -> still a brand, still dropped.
    assert not any("zylo" in k for k in kws), f"competitor brand survived: {kws}"


def test_word_salad_seed_phrases_never_become_seeds():
    """Apple autocompletes almost ANY string with ~10 hints (it substring-matches
    app names in any word order), so hint COUNT passes junk: live, 'tracker habit'
    and 'habit tracker' both returned 10 hints. Only hints that extend the typed
    prefix prove a real query — the seeder must count those."""
    async def order_sensitive(request):
        if "MZSearchHints" in request.url.path:
            term = request.url.params.get("term", "")
            if term.startswith("private browser"):    # the one real query
                body = "".join(f"<string>{term} {s}</string>" for s in ("vpn", "app", "fast"))
            else:                                     # junk: app-name hints, no prefix match
                body = "<string>some app name</string>" * 6
            return httpx.Response(200, text=f"<dict>{body}</dict>")
        return httpx.Response(200, json={"results": _APPS})

    eng = AsoEngine(transport=httpx.MockTransport(order_sensitive), seed_llm=False,
                    cache_dir=Path(tempfile.mkdtemp()) / "aso")
    seeds = asyncio.run(eng.seeds_for(DESC, "us"))
    assert seeds == ["private browser"], seeds


def test_dead_serp_supply_terms_are_dropped():
    """A supply term can pass reverse-SERP while its winners have ~zero ratings —
    the shovel apps that stuffed it into their titles ARE the niche, so the check
    is self-confirming. Near-zero difficulty there means no demand, not an easy
    win: live, 'smart reminders' (top-3 ratings 3/0/0) ranked #1 for a habit
    tracker. Demand terms with a dead SERP are the opposite — users provably type
    them and nobody serves them — so they must survive."""
    dead = [{"trackId": 90 + i, "trackName": f"Notify{i} Smart Reminders",
             "userRatingCount": i, "description": "smart reminders daily",
             "trackViewUrl": ""} for i in range(3)]

    async def split(request):
        if "MZSearchHints" in request.url.path:
            term = request.url.params.get("term", "x")
            # "daily"/"fast" are niche vocabulary (dead descs / _APPS titles), so
            # these demand terms clear the relevance gate; stopword modifiers
            # ("pro", "free") would be rejected there and never reach _verify.
            body = "".join(f"<string>{term} {s}</string>" for s in ("daily", "fast"))
            return httpx.Response(200, text=f"<dict>{body}</dict>")
        if request.url.host == "itunes.apple.com":
            res = dead if "smart" in request.url.params.get("term", "") else _APPS
            return httpx.Response(200, json={"results": res})
        return httpx.Response(200, text=_PAGE)

    eng = AsoEngine(transport=httpx.MockTransport(split), seed_llm=False,
                    cache_dir=Path(tempfile.mkdtemp()) / "aso")
    rows = asyncio.run(eng.harvest_seeds(["private browser", "smart reminders"], "us"))
    kws = [r["kw"] for r in rows]
    assert "smart reminders" not in kws and "smart" not in kws, \
        f"dead-SERP supply term survived: {kws}"
    assert any(r["src"] == "demand" and "smart" in r["kw"] for r in rows), \
        "a demand term with a dead SERP is the launch jackpot and must survive"
    assert any("private" in k or "browser" in k for k in kws), \
        "the guard must not empty the live half of the harvest"


# ---- model split: the writer does not need a reasoning model -------------

def _cfg(**kw):
    from asc_pipeline.config import Config
    return Config(asc_key_id="K", asc_issuer_id="I", asc_p8_path="k.p8",
                  nvidia_api_keys=["x"], **kw)


def test_writer_shares_the_content_client_when_no_override():
    from asc_pipeline.orchestrator import build_manufacture_clients
    content, writer = build_manufacture_clients(_cfg())
    assert content is writer, "an unset ASO_WRITER_MODEL must not open a second client"


def test_writer_model_override_splits_clients_but_shares_the_key_pool():
    """Two pools over one set of keys would each believe they own the full RPM
    budget and rate-limit each other into 429s."""
    from asc_pipeline.orchestrator import build_manufacture_clients
    cfg = _cfg(aso_writer_model="nvidia/some-fast-instruct")
    content, writer = build_manufacture_clients(cfg)
    assert content is not writer
    assert content._pool is writer._pool
    assert writer._model == "nvidia/some-fast-instruct"
    assert content._model == cfg.nvidia_model


def test_writer_model_identical_to_the_main_model_is_not_a_split():
    """Naming the same model is not a reason to open a second client and pool."""
    from asc_pipeline.orchestrator import build_manufacture_clients
    cfg = _cfg()
    cfg.aso_writer_model = cfg.nvidia_model
    content, writer = build_manufacture_clients(cfg)
    assert content is writer


def test_close_llm_closes_each_distinct_client_exactly_once():
    """The two are usually the SAME object; closing a shared httpx client twice
    while a sibling agent is still streaming tears that stream down."""
    from asc_pipeline.orchestrator import close_llm

    class C:
        def __init__(self):
            self.n = 0

        async def aclose(self):
            self.n += 1

    a = C()
    asyncio.run(close_llm(a, a))
    assert a.n == 1
    b, c = C(), C()
    asyncio.run(close_llm(b, c, None))
    assert (b.n, c.n) == (1, 1)


def test_graph_routes_only_the_writer_to_the_aso_client():
    """Agent-1 and Agent-2 must stay on the content model even when the writer is
    split off — the description is the field that needs the better model."""
    seen = []

    def make(tag):
        class C:
            async def generate(self, system_prompt, user_prompt, repair_feedback=None,
                               temperature=None):
                if system_prompt.startswith("You are the developer"):
                    seen.append(("content", tag))
                    return json.dumps(CONTENT)
                if system_prompt.startswith("You map an app's"):
                    seen.append(("privacy", tag))
                    return json.dumps({"dataTypes": []})
                seen.append(("aso", tag))
                return json.dumps({"titleSuffix": "", "subtitle": "Ad blocker",
                                   "keywords": "blocker,vpn"})
        return C()

    out = asyncio.run(run_manufacture(make("main"), CONCEPT, aso=StubEngine(ROWS),
                                      aso_client=make("writer")))
    assert out["submission"] is not None
    assert ("content", "main") in seen
    assert ("aso", "writer") in seen
    assert ("aso", "main") not in seen
    # Agent-2 never reached a model at all: CONCEPT declares no collection, so the
    # privacy mapper short-circuits to [] instead of spending a generation on it.
    assert not any(stage == "privacy" for stage, _ in seen)


def test_privacy_agent_costs_a_generation_only_when_data_is_collected():
    """The pipeline's cheapest LLM call is the one it does not make."""
    calls = []

    class C:
        async def generate(self, system_prompt, user_prompt, repair_feedback=None,
                           temperature=None):
            calls.append(system_prompt[:20])
            if system_prompt.startswith("You are the developer"):
                return json.dumps(CONTENT)
            if system_prompt.startswith("You map an app's"):
                return json.dumps({"dataTypes": [
                    {"dataType": "Email Address", "linkedToIdentity": True,
                     "usedForTracking": False, "purposes": ["App Functionality"]}]})
            return json.dumps({"titleSuffix": "", "subtitle": "Ad blocker and VPN",
                               "keywords": "blocker,vpn"})

    asyncio.run(run_manufacture(C(), CONCEPT, aso=StubEngine(ROWS)))
    assert len(calls) == 2                       # content + ASO writer, no privacy call

    collects = {**CONCEPT, "privacy": {"collects_data": True, "collected": [
        {"data": "email address", "purpose": "app functionality",
         "linked_to_user": True, "used_for_tracking": False}]}}
    calls.clear()
    asyncio.run(run_manufacture(C(), collects, aso=StubEngine(ROWS)))
    assert len(calls) == 3                       # content + privacy + ASO writer


# ---- Apple's 100-byte budget must actually be spent -----------------------

def test_keyword_field_is_topped_up_to_the_byte_budget():
    """An unspent byte is a query the app cannot be found by. A live run returned
    "web,browsing" — 12 bytes used, 88 of Apple's 100 wasted."""
    rows = [_row(k, 50, 1000) for k in
            ["ad blocker", "private browser", "vpn", "incognito", "tracker shield",
             "secure web", "fast browsing", "no ads", "data saver", "tab manager"]]
    out = asyncio.run(run_manufacture(
        _client(lambda u: json.dumps({"titleSuffix": "", "subtitle": "Fast and private",
                                      "keywords": "blocker"})),
        CONCEPT, aso=StubEngine(rows)))
    kws = out["submission"]["listings"][0]["keywords"]
    used = len(kws.encode("utf-8"))
    assert used > 60, f"only {used}/100 bytes spent: {kws}"
    assert used <= limits.KEYWORDS_MAX_BYTES
    assert kws.startswith("blocker")           # the model's own pick keeps its place


def test_topup_never_repeats_a_word_the_name_or_subtitle_already_carries():
    """Apple combines name + subtitle + keywords, so a repeat buys nothing."""
    from asc_pipeline.generation.aso_writer import _topup_keywords
    rows = [_row("ad blocker", 50, 1000), _row("private browser", 40, 900),
            _row("vpn", 30, 100)]
    out = _topup_keywords("", rows, "Acme: Ad Blocker", "Private browsing", 100)
    words = out.split(",")
    assert "ad" not in words and "blocker" not in words        # in the name
    assert "private" not in words and "browsing" not in words  # in the subtitle
    assert "vpn" in words


def test_topup_never_exceeds_the_byte_cap_with_multibyte_terms():
    from asc_pipeline.generation.aso_writer import _topup_keywords
    rows = [_row(t, 50, 1000) for t in
            ["café", "señor", "über", "naïve", "résumé", "piñata", "crème", "fiancé",
             "jalapeño", "smörgås", "façade", "kürbis", "mañana", "trés", "año"]]
    out = _topup_keywords("", rows, "Acme", "Fast", 100)
    assert len(out.encode("utf-8")) <= 100
    assert out                                                  # and it did fill something


def test_lowercase_title_term_is_capitalised_but_acronyms_survive():
    """The shortlist holds lowercase search terms; a store title is not lowercase.
    "Acme: private" reads as a bug, "Acme: VPN Browser" must not become "Vpn"."""
    rows = [_row("private", 70, 49000), _row("vpn browser", 60, 30000)]
    assert _snap_to_shortlist("private", rows, "Acme") == "Private"
    assert _snap_to_shortlist("VPN Browser", rows, "Acme") == "VPN Browser"
    assert _snap_to_shortlist("Private", rows, "Acme") == "Private"


def test_engine_and_config_defaults_do_not_drift():
    """AsoEngine's own defaults are what tests and tools/aso_rank.py get; Config's
    are what the pipeline gets. They must be the same numbers."""
    from asc_pipeline.config import Config
    cfg = Config(asc_key_id="K", asc_issuer_id="I", asc_p8_path="k.p8", nvidia_api_keys=["x"])
    eng = AsoEngine()
    assert (eng.cap, eng.apps_per_seed, eng.anchors, eng.subtitle_apps) == \
           (cfg.aso_cap, cfg.aso_apps_per_seed, cfg.aso_anchors, cfg.aso_subtitle_apps)
    assert (eng.concurrency, eng.timeout_seconds, eng.seed_llm) == \
           (cfg.aso_concurrency, cfg.aso_timeout_seconds, cfg.aso_seed_llm)
    # 48, not 24: a live E2E at 24 ran the keyword field dry at 40 of 100 bytes.
    assert cfg.aso_cap == 48


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")
