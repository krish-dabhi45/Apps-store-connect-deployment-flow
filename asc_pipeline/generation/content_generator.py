"""Agent-1: Content — the whole App Store listing, in one JSON answer, driven by
a guardrail system prompt (generation/prompts.py) and enforced by a validator via
the shared repair loop (generation/agent_loop.py).

It writes every listing field: the three Apple ranks (name, subtitle, keywords)
and the body copy (description, promotionalText, whatsNew, reviewNotes,
ageRating). It runs on the NVIDIA model, like every other agent here — one
provider, one model, no web search.

The ranked fields carry deterministic hygiene the model is never asked to do:
keyword de-duplication against the name and subtitle, the 100-byte fit, and a
rejection of a NAME that is a keyword list rather than a phrase. Each is
mechanically decidable, and a repair round costs a full regeneration of the
description along with everything else.
"""

from __future__ import annotations

import json
import logging
import re

from ..validators import age_rating, limits, semantic
from .agent_loop import Findings, LLMClient, run_agent
from .disclosure import append_disclosure, build_purchase_disclosure as disclosure_block
from .prompts import AGENT2_CONTENT

log = logging.getLogger(__name__)

_CONTENT_LIMITS = {
    "name": limits.NAME_MAX_CHARS,
    "subtitle": limits.SUBTITLE_MAX_CHARS,
    "description": limits.DESCRIPTION_MAX_CHARS,
    "promotionalText": limits.PROMOTIONAL_TEXT_MAX_CHARS,
    "whatsNew": limits.WHATS_NEW_MAX_CHARS,
    "reviewNotes": limits.DESCRIPTION_MAX_CHARS,
}
# promotionalText is included: it is a real ASO surface (170 chars, shown above
# the description) and it is the only listing field Apple lets you change WITHOUT
# shipping a new build or a review cycle. Leaving it empty forfeits that slot, so
# it is generated from the input like every other field rather than skipped.
_REQUIRED_CONTENT = ("name", "subtitle", "keywords", "description", "promotionalText")

# The three fields Apple ranks, in the order it weights them. One tuple so the
# JSON artifact, the aggregator and the tests cannot drift apart.
RANKED_FIELDS = ("name", "subtitle", "keywords")


def ranked_json(listing: dict, indent: int | None = 2) -> str:
    """The three ranked fields as JSON, always in weight order."""
    return json.dumps({k: listing[k] for k in RANKED_FIELDS}, indent=indent,
                      ensure_ascii=False)


def build_content_user(concept: dict) -> str:
    lines = [
        # The reserved brand is context, not an instruction to keep it: the name
        # this agent writes is the one that ships, and push_api falls back to the
        # reserved brand only if Apple 409s it as a duplicate.
        ("You write the whole listing, including the app NAME, SUBTITLE and KEYWORD "
         "field - the three Apple ranks."
         + (f" The reserved/placeholder brand is '{concept['app_name']}' - you may keep "
            f"it, extend it, or replace it with a stronger name."
            if (concept.get("app_name") or "").strip() else "")),
        f"App pitch: {concept.get('pitch', '')}",
    ]
    # Only fields the input actually carries. A bare "Features:" with nothing after
    # it is not neutral — it states that the app has none, and the model then writes
    # the FEATURES bullets from whatever it can mine out of the pitch. Observed on a
    # live run whose input.json had features: [] and audience: "".
    for label, value in (("Features", ", ".join(concept.get("features") or [])),
                         ("Audience", concept.get("audience") or ""),
                         ("Tone", concept.get("tone") or ""),
                         ("Category", concept.get("primaryCategory") or ""),
                         ("Version", concept.get("versionString") or "")):
        if value.strip():
            lines.append(f"{label}: {value}")
    # Apple requires a What's New entry on every version after the first, so the
    # instruction has to follow the actual input instead of always claiming a
    # first release — that hardcoded claim silently emptied whatsNew even for
    # version 2.1.0 and 4.0.0 inputs, which Apple rejects.
    changelog = [c for c in concept.get("changelog", []) if c and c.strip()]
    if changelog:
        lines.append("Changes in this version (write whatsNew from exactly these, "
                     "no invented items): " + "; ".join(changelog))
    else:
        lines.append("First release with no changelog — leave whatsNew empty.")
    # The purchase disclosure is appended deterministically after generation, so
    # the model must not write its own version of it AND must leave room for it:
    # its length is reserved from the 4000-char description budget.
    if concept.get("has_purchases") and concept.get("monetization") is not None:
        reserve = len(disclosure_block(concept["monetization"])) + 2
        budget = limits.DESCRIPTION_MAX_CHARS - reserve
        lines.append(
            f"This app sells in-app purchases. A {reserve}-character purchase "
            f"disclosure is appended automatically AFTER your description, so write "
            f"the description in at most {budget} characters (NOT {limits.DESCRIPTION_MAX_CHARS}) "
            f"and do NOT write any subscription prices, renewal terms, or "
            f"Terms/Privacy links yourself.")
    return "\n".join(lines)


def fit_keywords_to_byte_limit(keywords: str, max_bytes: int) -> str:
    """Drops trailing comma-separated terms — never edits or invents one — until
    the string fits Apple's UTF-8 byte cap. Deterministic here rather than asked
    for in the prompt: models count UTF-8 bytes unreliably (non-ASCII costs 2-4
    bytes a char) and regenerate a differently-oversized list every attempt
    instead of converging."""
    if len(keywords.encode("utf-8")) <= max_bytes:
        return keywords
    terms = keywords.split(",")
    while terms and len(",".join(terms).encode("utf-8")) > max_bytes:
        terms.pop()
    return ",".join(terms)


def _normalize_keywords(raw: str) -> str:
    """Apple's own format: lowercase, comma-separated, no spaces, no duplicates —
    a space after a comma and a repeated term both spend budget for nothing.

    Does NOT byte-fit. The trim has to run last, after the already-ranked terms
    are dropped: cutting the tail first throws away terms that the drop was about
    to make room for.
    """
    seen: list[str] = []
    for term in raw.split(","):
        term = term.strip().lower()
        if term and term not in seen:
            seen.append(term)
    return ",".join(seen)


def _drop_keywords_already_ranked(keywords: str, *fields: str) -> str:
    """Drop keyword terms whose ROOT already appears in the name or subtitle, or
    in an earlier keyword.

    Apple indexes the three fields as one stemmed bag, so "pace" in the name and
    "pace" in the keyword field buy one ranking slot between them, not two. That
    is mechanically decidable, so it is fixed here rather than sent back through
    a repair round trip — and a round trip here is not cheap: a live run spent
    25 seconds of Agent-1's third and last attempt on a rejection whose whole
    content was four keywords repeating the title, then halted the run.

    Never edits or invents a term, only drops, and hands back the original if
    every term collides, so the field is never emptied.
    """
    seen = {semantic.root(w) for f in fields for w in semantic.words(f)}
    kept = []
    for term in (t.strip() for t in keywords.split(",")):
        if not term:
            continue
        roots = {semantic.root(w) for w in term.lower().split()}
        if roots & seen:
            continue
        seen |= roots
        kept.append(term)
    return ",".join(kept) if kept else keywords


_LIST_SEPARATORS = re.compile(r"[,/|•·]")
# A word that only appears in a sentence, never between two keywords. Counting
# separators alone is not enough: "Crop, relight, and export" has two commas and
# is ordinary English, while "Run Tracker, GPS, Pace" has two and is a CSV.
_CONNECTORS = re.compile(r"(?:^|\s)(?:and|&|with|for|your|the|to|in|on|plus|from)(?:\s|$)",
                         re.IGNORECASE)




def _reads_as_a_list(text: str) -> bool:
    """Two or more separators and not one connecting word — that is a list."""
    return len(_LIST_SEPARATORS.findall(text)) >= 2 and not _CONNECTORS.search(text)


def _fit_text_to_char_limit(text: str, max_chars: int) -> str:
    """Trim free-text prose to Apple's character cap WITHOUT inventing words —
    never edits or adds text, only drops from the end.

    An LLM cannot reliably count characters, so the repair loop regenerates a
    fresh promotionalText each attempt and lands over the cap by a DIFFERENT
    amount every time (observed in the wild: 211 -> 187 -> 249) instead of
    converging. Prompt-only length control is probabilistic; this makes the cap
    deterministic.

    Prefer dropping whole trailing sentences so the result still reads as
    finished copy. Only if even the first sentence is over the cap do we fall
    back to cutting at the last word boundary that fits, then strip any dangling
    punctuation so it does not end mid-clause.
    """
    if not text or len(text) <= max_chars:
        return text
    # 1) Keep as many leading whole sentences as fit under the cap.
    kept = ""
    for part in re.split(r"(?<=[.!?])\s+", text.strip()):
        candidate = f"{kept} {part}".strip() if kept else part
        if len(candidate) <= max_chars:
            kept = candidate
        else:
            break
    if kept:
        return kept
    # 2) Even the first sentence overflows — cut at the last word boundary within
    #    the cap and drop trailing separators so it does not end mid-word/clause.
    clipped = text[:max_chars]
    if " " in clipped:
        clipped = clipped[:clipped.rfind(" ")]
    return clipped.rstrip(" ,;:-–—") or text[:max_chars]


def _validate_content(data, concept: dict | None = None) -> tuple[dict, Findings]:
    if not isinstance(data, dict):
        return {}, [semantic.Finding("agent2_content", "not_object", "expected a JSON object")]
    findings: Findings = []
    concept = concept or {}
    # The purchase disclosure is appended AFTER validation, and its length is
    # RESERVED from the description budget here — so the model is held to
    # `4000 - block` for its own text and the model+block total always fits
    # Apple's 4000-char cap. (Appending first then checking against 4000 made a
    # long-but-valid description fail on a limit it could not see or fix.)
    monetization = concept.get("monetization")
    block = disclosure_block(monetization) if monetization is not None else ""
    block_reserve = len(block) + 2 if block else 0  # +2 for the "\n\n" separator
    # whatsNew must be non-empty exactly when the input carries a changelog:
    # Apple requires it on every version after the first, and forbids inventing
    # changes that did not happen.
    changelog = [c for c in concept.get("changelog", []) if c and c.strip()]
    if changelog and not (data.get("whatsNew") or "").strip():
        findings.append(semantic.Finding(
            "content.whatsNew", "missing",
            "whatsNew is required for an update — write it from the supplied changelog"))
    for key in _REQUIRED_CONTENT:
        if not isinstance(data.get(key), str) or not data.get(key):
            findings.append(semantic.Finding(f"content.{key}", "missing", f"{key} missing or empty"))
    # promotionalText is free-form prose the model routinely overshoots and cannot
    # regenerate its way under the cap (211 -> 187 -> 249, never converging). Fit
    # it deterministically here — sentence-trim, never invent — so a length
    # overshoot never halts manufacture. A live deploy once paid 618.9s to
    # regenerate an entire 4000-character description because a short field was
    # six characters over; character counting is not something an LLM does
    # reliably, so asking more insistently only changes how often it is wrong.
    trimmed: dict[str, int] = {}          # field -> length the model wrote, before the cut
    if isinstance(data.get("promotionalText"), str):
        fitted = _fit_text_to_char_limit(data["promotionalText"],
                                         limits.PROMOTIONAL_TEXT_MAX_CHARS)
        if fitted != data["promotionalText"]:
            trimmed["promotionalText"] = len(data["promotionalText"])
        data["promotionalText"] = fitted
    # description is the field whose cap is DYNAMIC: the appended purchase
    # disclosure is reserved out of the 4000, so an IAP app's real ceiling is
    # 4000 - block_reserve (3588 for a 2-sub + 1-IAP app), a number the model is
    # never shown and cannot count to anyway. Trim it sentence-first exactly like
    # promotionalText; the disclosure is appended AFTER this, into the room
    # reserved for it, so cutting the model's own prose never touches a
    # legally-required term.
    if isinstance(data.get("description"), str):
        _desc_cap = limits.DESCRIPTION_MAX_CHARS - block_reserve
        fitted = _fit_text_to_char_limit(data["description"], _desc_cap)
        if fitted != data["description"]:
            trimmed["description"] = len(data["description"])
        data["description"] = fitted
    # Deterministic first, repair only for what a machine cannot fix. Order is
    # load-bearing: normalise, drop what the name and subtitle already rank for,
    # then trim to the byte cap — trimming first discards terms the drop was
    # about to make room for.
    dropped: list[str] = []
    if isinstance(data.get("keywords"), str):
        normalized = _normalize_keywords(data["keywords"])
        kept = _drop_keywords_already_ranked(normalized, data.get("name", ""),
                                             data.get("subtitle", ""))
        data["keywords"] = fit_keywords_to_byte_limit(kept, limits.KEYWORDS_MAX_BYTES)
        dropped = [t for t in normalized.split(",") if t and t not in kept.split(",")]
    # The NAME only. Apple treats a keyword list in the app name as metadata
    # stuffing (App Review 2.3.7), and it spends the heaviest ranking field on
    # something no one reads — the live answer was "Run Tracker, GPS, Pace".
    #
    # The SUBTITLE is deliberately exempt: "Record, transcribe, export" and
    # "Scan, Sign, Send" are ordinary, effective subtitles, and rejecting them
    # sends the model back for a field that was already right.
    if isinstance(data.get("name"), str) and _reads_as_a_list(data["name"]):
        findings.append(semantic.Finding(
            "content.name", "keyword_list",
            f"{data['name']!r} is a list of keywords, not a name — Apple rejects "
            f"keyword lists in metadata (App Review 2.3.7). Write it as readable "
            f"English, e.g. 'Run Tracker: GPS Pace' rather than 'Run, GPS, Pace'"))
    for key, max_chars in _CONTENT_LIMITS.items():
        if isinstance(data.get(key), str):
            eff_max = max_chars - block_reserve if key == "description" else max_chars
            findings += semantic.check_curse_words(f"content.{key}", data[key])
            findings += semantic.check_char_limit(f"content.{key}", data[key], eff_max)
            # Banned vague filler ("seamless", "game-changer"). Skipped on
            # reviewNotes: it is private to Apple's reviewer, never published, so
            # a filler word there is not worth a full regeneration of every field.
            if key != "reviewNotes":
                findings += semantic.check_banned_words(f"content.{key}", data[key])
            # Backstop, not the primary defence: yaml_io scrubs every parsed string
            # through semantic.scrub, so this can only fire if a value reached the
            # validator without going through parse_json.
            findings += semantic.check_llm_noise(f"content.{key}", data[key])
    # Apple's caps are a ceiling; leaving them half-spent forfeits page real
    # estate. Checked ONLY on fields the trim above did not touch: a trimmed field
    # is short because we cut it, and failing the model for our own cut would loop
    # it forever.
    if isinstance(data.get("keywords"), str) and data["keywords"].strip():
        findings += semantic.check_keywords_bytes("content.keywords", data["keywords"])
        findings += semantic.check_budget_use(
            "content.keywords", data["keywords"], limits.KEYWORDS_MIN_BYTES,
            limits.KEYWORDS_MAX_BYTES, unit="bytes")
    # Apple indexes name + subtitle + keywords as ONE bag, so a word in two of
    # them buys no extra query. The keyword collisions are already gone (dropped
    # above); what reaches here is prose only the model can rewrite.
    findings += semantic.check_field_overlap(
        {k: data.get(k, "") for k in RANKED_FIELDS}, prefix="content.")
    for _field, _floor, _cap in (
            ("name", limits.NAME_MIN_CHARS, limits.NAME_MAX_CHARS),
            ("subtitle", limits.SUBTITLE_MIN_CHARS, limits.SUBTITLE_MAX_CHARS),
            ("promotionalText", limits.PROMOTIONAL_TEXT_MIN_CHARS, limits.PROMOTIONAL_TEXT_MAX_CHARS),
            ("description", limits.DESCRIPTION_MIN_CHARS, limits.DESCRIPTION_MAX_CHARS)):
        if _field not in trimmed and isinstance(data.get(_field), str) and data[_field].strip():
            findings += semantic.check_budget_use(
                f"content.{_field}", data[_field], _floor, _cap)
        elif _field in trimmed and len(data.get(_field) or "") < _floor:
            # The cut is ours, but the overshoot that forced it is the model's, and
            # here the two combine into a field that ships under its floor. Blaming
            # the model for a trim that still cleared the floor is the loop the skip
            # exists to prevent; this is the other case, and it says both numbers so
            # the fix is one rewrite, not a guess.
            findings.append(semantic.Finding(
                f"content.{_field}", "trimmed_below_floor",
                f"{trimmed[_field]} chars was over the {_cap} cap, and trimming it at a "
                f"word boundary left only {len(data[_field])} - under the {_floor} minimum. "
                f"Write it between {_floor} and {_cap} characters so nothing is cut"))
    if dropped and any(f.field == "content.keywords" for f in findings):
        # Without this the model is told its 100-byte list is "only 74 of 100
        # bytes used" and cannot account for the gap, so it re-sends the same list.
        findings.append(semantic.Finding(
            "content.keywords", "auto_dropped",
            f"{len(dropped)} of your keywords were removed automatically because the "
            f"name or subtitle already ranks for them ({', '.join(dropped)}) — replace "
            f"them with different terms"))
    findings += age_rating.validate_age_rating("content.ageRating", data.get("ageRating"))
    # Append only once findings are gathered on the model's own text. The append
    # is idempotent, so a repair-loop retry never stacks two blocks.
    if block and isinstance(data.get("description"), str):
        data["description"] = append_disclosure(data["description"], monetization)
        # The model was held to 4000 - block_reserve and the block is exactly
        # block_reserve, so the sum fits by construction — but "by construction" is
        # what the reserve arithmetic asserts, not what anyone measured. Measure it:
        # this is the only field whose shipped value is assembled after its check.
        findings += semantic.check_char_limit(
            "content.description", data["description"], limits.DESCRIPTION_MAX_CHARS)
    return data, findings


def make_agent1_content(client: LLMClient, max_attempts: int, temperature: float | None = None,
                        name_ready=None):
    """`name_ready` is resolved with the app name the moment there is one — or with
    None if there never is. App creation needs a name before manufacture as a
    whole finishes, and the alternative is the working title in input.app.name.
    Resolved on BOTH paths: an unresolved waiter would hang provisioning behind a
    failed agent."""
    def publish(value: str | None) -> None:
        if name_ready is not None and not name_ready.done():
            name_ready.set_result(value)

    async def node(state: "ManufactureState") -> dict:
        concept = state["concept"]
        try:
            value, feedback = await run_agent(
                client, "agent1_content", AGENT2_CONTENT, build_content_user(concept),
                temperature, max_attempts,
                lambda data: _validate_content(data, concept))
        except BaseException:
            publish(None)
            raise
        if value is None:
            publish(None)
            return {"findings": [semantic.Finding("agent1_content", "repair_exhausted", feedback or "")]}
        publish(value.get("name"))
        log.info("agent1_content: name=%r subtitle=%r keywords=%d/%d bytes",
                 value.get("name"), value.get("subtitle"),
                 len(value.get("keywords", "").encode("utf-8")), limits.KEYWORDS_MAX_BYTES)
        return {"content": value}
    return node
