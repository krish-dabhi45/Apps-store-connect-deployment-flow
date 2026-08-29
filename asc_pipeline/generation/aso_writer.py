"""Agent-4a: ASO Writer — the sub-agent that packs Agent-4's verified keyword
table into the three fields Apple actually ranks.

Input:  Agent-1's finished description + Agent-4's SERP-verified ranked rows.
Output: state["aso_listing"] = {name, subtitle, keywords}, which the aggregator
        uses INSTEAD of the three fields Agent-1 guessed (graph.py).

The store display NAME is not the model's to invent. input_validator pins it to
`app.name` because Apple enforces global name uniqueness and a re-manufactured
generic name 409s DUPLICATE.DIFFERENT_ACCOUNT against another account's app. So
the sub-agent writes a `titleSuffix` instead and this node composes
"Brand: Suffix" within the 30-char cap — the brand stays the unique anchor the
app record was created under, and the ranked term still lands in Apple's
heaviest-weighted field. If there is no room, the suffix is dropped, not the brand.

Three guards run deterministically here rather than through the repair loop,
because each is mechanically decidable and a repair round trip is an LLM call on
manufacture's critical path:
  - keyword terms outside the verified table / description are DROPPED (an
    unverified keyword is exactly what Agent-4 exists to prevent),
  - terms repeating a word in the composed name are dropped (Apple already
    indexes the name; the repeat only spends the 100-byte budget),
  - the 100-byte cap is enforced by dropping trailing terms.
Length of titleSuffix and subtitle stays in the repair loop: they are 26/30-char
creative fields where a machine trim produces a mangled phrase, and the model
converges on them in one retry.

A failure here NEVER halts the deploy. Agent-1's own validated name/subtitle/
keywords are a shippable listing — this agent only improves on them, so an
exhausted repair loop or an empty keyword table falls back to them and logs.
"""

from __future__ import annotations

import logging
import re

from ..validators import limits, semantic
from .agent_loop import Findings, LLMClient, run_agent
from .aso_score import _toks
from .content_generator import _fit_keywords_to_byte_limit
from .prompts import ASO_WRITER

log = logging.getLogger(__name__)

TITLE_SUFFIX_MAX_CHARS = 26   # 30-char name cap minus the shortest sane "B: " brand join
_TABLE_ROWS = 25              # ranked terms offered for subtitle + keywords
_TITLE_CANDIDATES = 4         # shortlist size for the title slot
_GIST_CHARS = 400             # enough description to judge truthfulness, not to re-read


def title_candidates(rows: list[dict], app_name: str, limit: int = _TITLE_CANDIDATES) -> list[dict]:
    
    brand_words = {w.lower().strip(":-") for w in (app_name or "").split()}
    out = []
    for r in rows:
        kw = r["kw"]
        if len(kw) > TITLE_SUFFIX_MAX_CHARS:
            continue
        words = {w.lower() for w in kw.split()}
        if words <= brand_words:
            continue
        out.append(r)
        if len(out) == limit:
            break
    return out


def _gist(description: str, limit: int = _GIST_CHARS) -> str:
    """Enough of the description to judge whether a keyword is truthful. The writer
    is not rewriting the copy, so shipping all 4000 characters bought nothing and
    cost a reasoning model minutes of deliberation. Cut on a sentence boundary."""
    text = (description or "").strip()
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = max(head.rfind(". "), head.rfind("! "), head.rfind("? "))
    return (head[:cut + 1] if cut > limit // 2 else head.rsplit(" ", 1)[0]) + " ..."


def build_writer_user(description: str, rows: list[dict], app_name: str) -> str:
    """Two ORDERED lists and nothing else.

    The scores are deliberately absent. Ranking is arithmetic already done by
    aso_keywords.opportunity, so showing opportunity/popularity/difficulty/tier per
    row only invites the model to re-derive a decision it has been given — on a
    reasoning model that re-derivation is the bulk of the wall clock. Position in
    the list carries the entire ranking.
    """
    cands = title_candidates(rows, app_name)
    shortlist = "\n".join(f"{i}. {r['kw']}" for i, r in enumerate(cands, 1)) \
        or '(none — output "" for titleSuffix)'
    keywords = ", ".join(r["kw"] for r in rows[:_TABLE_ROWS])
    return (
        f"Brand name (do NOT repeat its words in any field): {app_name}\n\n"
        f"What the app does: {_gist(description)}\n\n"
        f'TITLE CANDIDATES (ranked best first — copy one exactly, or ""):\n{shortlist}\n\n'
        f"KEYWORDS (ranked best first — use only these words):\n{keywords}\n\n"
        f"JSON with titleSuffix, subtitle, keywords:")


def _validate_aso(data, app_name: str = "") -> tuple[dict, Findings]:
    if not isinstance(data, dict):
        return {}, [semantic.Finding("agent4a_aso", "not_object", "expected a JSON object")]
    findings: Findings = []
    for key in ("titleSuffix", "subtitle", "keywords"):
        if not isinstance(data.get(key), str):
            findings.append(semantic.Finding(f"aso.{key}", "missing", f"{key} missing or not a string"))
    if findings:
        return data, findings
    # titleSuffix may be empty (no term worth the slot); the other two may not.
    for key in ("subtitle", "keywords"):
        if not data[key].strip():
            findings.append(semantic.Finding(f"aso.{key}", "missing", f"{key} is empty"))
    findings += semantic.check_char_limit("aso.titleSuffix", data["titleSuffix"], TITLE_SUFFIX_MAX_CHARS)
    findings += semantic.check_char_limit("aso.subtitle", data["subtitle"], limits.SUBTITLE_MAX_CHARS)
    for key in ("titleSuffix", "subtitle", "keywords"):
        findings += semantic.check_curse_words(f"aso.{key}", data[key])
    # The subtitle is the one field a machine cannot de-duplicate without mangling
    # the prose, so a word it shares with the title (brand + suffix) is fixed by
    # the model, not stripped. Apple indexes title and subtitle together, so the
    # repeat is a wasted, visible slot. Keyword overlap is NOT checked here — it is
    # dropped deterministically in the node, no round trip.
    reserved = {_stem(w) for w in _words(app_name) | _words(data["titleSuffix"])}
    dupes = sorted({w for w in _words(data["subtitle"]) if _stem(w) in reserved})
    if dupes:
        findings.append(semantic.Finding(
            "aso.subtitle", "repeats_title",
            f"subtitle repeats title word(s) {', '.join(dupes)} — Apple indexes the "
            f"title and subtitle together, so rewrite the subtitle with different keywords"))
    return data, findings


def compose_name(app_name: str, title_suffix: str) -> str:
    """"Brand" + the ranked term, inside Apple's 30-char name cap. The brand is
    never trimmed to make room — it is the uniqueness anchor; the suffix is."""
    suffix = (title_suffix or "").strip()
    if not suffix:
        return app_name
    joined = f"{app_name}: {suffix}"
    if len(joined) <= limits.NAME_MAX_CHARS:
        return joined
    room = limits.NAME_MAX_CHARS - len(app_name) - 2      # 2 = ": "
    if room < 4:                                          # no usable room; ship the brand alone
        return app_name
    clipped = suffix[:room]
    if " " in clipped:
        clipped = clipped[:clipped.rfind(" ")]            # never end mid-word
    clipped = clipped.rstrip(" ,;:-")
    return f"{app_name}: {clipped}" if len(clipped) >= 4 else app_name


def _stem(word: str) -> str:
    """Crude singular form. Apple stems the keyword field and the prompt asks for
    singulars, but the source text is full of plurals ("blocks trackers"), so a
    literal set match would reject `tracker` as unverified. Trailing -s only: real
    stemming would start conflating unrelated terms."""
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def _drop_unverified(keywords: str, rows: list[dict], description: str) -> str:
    """Keep only terms whose words came from the verified table or the description.
    A hallucinated keyword is the one failure mode Agent-4 exists to prevent, and
    it is decidable by set membership — so it is dropped here, not sent back
    through a repair round trip."""
    allowed = set()
    for r in rows:
        allowed.update(_toks(r["kw"]))
        allowed.update(w for w in r["kw"].lower().split() if len(w) <= 3)
    allowed.update(_toks(description))
    allowed = {_stem(w) for w in allowed}
    kept = [t for t in (x.strip() for x in keywords.split(","))
            if t and all(_stem(w) in allowed for w in t.lower().split())]
    return ",".join(kept) if kept else keywords          # never hand back an empty field


def _snap_to_shortlist(suffix: str, rows: list[dict], app_name: str) -> str:
    """Hold the model to the shortlist WITHOUT spending a repair round trip.

    Off-list means one of two things and both are handled here: the model wrote a
    variant of a listed term (case or plural), which is snapped back to the listed
    spelling; or it invented one, which is replaced by the top-opportunity
    candidate. Enforcing this through the repair loop instead would cost a full
    extra generation — minutes on a reasoning model — to fix a choice that is
    already decided by the ranking.
    """
    cands = title_candidates(rows, app_name)
    if not cands:
        return ""
    picked = (suffix or "").strip()
    if not picked:
        return ""                                     # the model may decline the slot
    norm = {_stem(w) for w in picked.lower().split()}
    for r in cands:
        if norm == {_stem(w) for w in r["kw"].lower().split()}:
            if picked.lower() != r["kw"].lower():
                return r["kw"].title()        # a variant (plural) -> the listed spelling
            # The shortlist is lowercase search terms; a title is not. Title-case an
            # all-lowercase answer ("private" -> "Private") but leave any casing the
            # model chose deliberately, so "VPN" and "AI" survive as acronyms.
            return picked if picked != picked.lower() else picked.title()
    log.warning("agent4a_aso_writer: titleSuffix %r is not on the shortlist — using the "
                "top-opportunity candidate %r", picked, cands[0]["kw"])
    return cands[0]["kw"].title()


def _words(text: str) -> set[str]:
    """Every word as written — no stopword list, no length floor. Used for
    exclusion sets, where dropping "ad", "tv", "ai" or "vpn" is the bug."""
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _dedupe_against(keywords: str, *fields: str) -> str:
    """Drop any keyword token that repeats a word already carried by a
    higher-priority field (the composed name, the subtitle). Apple indexes
    name + subtitle + keywords as one bag, so a word repeated across them spends a
    slot on a query the app already ranks for.

    Stemmed and word-level, matching _topup_keywords: "tracker" is dropped when the
    subtitle says "trackers", and a multi-word token is dropped if ANY of its words
    is already used. Never hands back an empty field — if every term collides, the
    original is kept for the byte-fit/top-up steps to work on rather than shipping
    an empty keyword field.
    """
    used = {_stem(w) for f in fields for w in _words(f)}
    kept = [t for t in (x.strip() for x in keywords.split(",")) if t
            and not any(_stem(w) in used for w in t.lower().split())]
    return ",".join(kept) if kept else keywords


def _topup_keywords(keywords: str, rows: list[dict], name: str, subtitle: str,
                    max_bytes: int) -> str:
    """Spend the rest of Apple's 100-byte keyword budget from the ranked terms.

    An unspent byte is a query the app cannot be found by, and models routinely
    stop early: a live run returned "web,browsing" — 12 bytes used, 88 wasted.
    Filling from the SAME ranked list the model was given is not invention, it is
    finishing the job in the order the ranking already decided.

    Words already carried by the name or the subtitle are skipped: Apple combines
    all three fields, so repeating one buys nothing and costs budget.
    """
    # NOT _toks here: it drops stopwords and anything under 3 characters, so a name
    # of "Acme: Ad Blocker" would leave "ad" un-excluded and the top-up would spend
    # budget re-adding a word Apple already indexes from the name. Raw words only.
    used = {_stem(w) for w in _words(name) | _words(subtitle)}
    terms = [t for t in (x.strip() for x in keywords.split(",")) if t]
    used |= {_stem(w) for t in terms for w in t.lower().split()}
    out = ",".join(terms)
    for r in rows:
        for word in r["kw"].lower().split():
            if _stem(word) in used or len(word) < 2:
                continue
            candidate = f"{out},{word}" if out else word
            if len(candidate.encode("utf-8")) > max_bytes:
                continue
            out, _ = candidate, used.add(_stem(word))
    return out


def make_agent4a_aso_writer(client: LLMClient, max_attempts: int, temperature: float | None = None):
    async def node(state: "ManufactureState") -> dict:  # noqa: F821
        rows = state.get("aso") or []
        content = state.get("content") or {}
        description = content.get("description", "")
        if not rows or not description:
            return {}                                    # fall back to Agent-1's three fields
        concept = state["concept"]
        app_name = concept.get("app_name") or content.get("name", "")
        value, feedback = await run_agent(
            client, "agent4a_aso_writer", ASO_WRITER,
            build_writer_user(description, rows, app_name),
            temperature, max_attempts,
            lambda data: _validate_aso(data, app_name))
        if value is None:
            # NOT a Finding: Agent-1's fields already passed the same validators,
            # so the run ships them rather than halting on a failed optimisation.
            log.warning("agent4a_aso_writer: repair exhausted (%s) — keeping Agent-1's "
                        "name/subtitle/keywords", feedback)
            return {}
        name = compose_name(app_name, _snap_to_shortlist(value["titleSuffix"], rows, app_name))
        subtitle = value["subtitle"]
        keywords = _drop_unverified(value["keywords"], rows, description)
        # Guarantee no keyword repeats a word already in the title or subtitle.
        keywords = _dedupe_against(keywords, name, subtitle)
        keywords = _fit_keywords_to_byte_limit(keywords, limits.KEYWORDS_MAX_BYTES)
        keywords = _topup_keywords(keywords, rows, name, subtitle,
                                   limits.KEYWORDS_MAX_BYTES)
        log.info("agent4a_aso_writer: name=%r subtitle=%r keywords=%d bytes",
                 name, subtitle, len(keywords.encode("utf-8")))
        return {"aso_listing": {"name": name, "subtitle": subtitle, "keywords": keywords}}
    return node
