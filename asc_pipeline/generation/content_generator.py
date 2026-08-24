"""Agent-1: Content — generates App Store listing text, driven by a guardrail
system prompt (generation/prompts.py) and enforced by a validator via the
shared repair loop (generation/agent_loop.py).
"""

from __future__ import annotations

import re

from ..validators import age_rating, limits, semantic
from .agent_loop import Findings, LLMClient, run_agent
from .disclosure import append_disclosure, build_purchase_disclosure as disclosure_block
from .prompts import AGENT1_CONTENT

_CONTENT_LIMITS = {
    "name": limits.NAME_MAX_CHARS, "subtitle": limits.SUBTITLE_MAX_CHARS,
    "description": limits.DESCRIPTION_MAX_CHARS, "promotionalText": limits.PROMOTIONAL_TEXT_MAX_CHARS,
    "whatsNew": limits.WHATS_NEW_MAX_CHARS, "reviewNotes": limits.DESCRIPTION_MAX_CHARS,
}
# promotionalText is included: it is a real ASO surface (170 chars, shown above
# the description) and it is the only listing field Apple lets you change WITHOUT
# shipping a new build or a review cycle. Leaving it empty forfeits that slot, so
# it is generated from the input like every other field rather than skipped.
_REQUIRED_CONTENT = ("name", "subtitle", "description", "keywords", "promotionalText")


def build_content_user(concept: dict) -> str:
    lines = [
        f"App pitch: {concept.get('pitch', '')}",
        f"Features: {', '.join(concept.get('features', []))}",
        f"Audience: {concept.get('audience', '')}",
        f"Tone: {concept.get('tone', '')}",
        f"Category: {concept.get('primaryCategory', '')}",
        f"Version: {concept.get('versionString', '')}",
    ]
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


def _strip_name_redundant_keywords(keywords: str, name: str) -> str:
    """Drops keyword tokens that repeat a word already in the app name — App
    Store search indexes the name, so such a keyword buys no extra discovery
    and only spends the 100-byte budget.

    Same rationale as _fit_keywords_to_byte_limit: this is mechanically
    decidable (word-level set membership, identical logic to
    semantic.check_keyword_name_redundancy, which the deploy Output Validator
    enforces as a hard human-halt). Fixing it deterministically here means
    Agent-1 never ships a redundant keyword that would otherwise dead-end the
    whole run at the pre-push gate. Never edits or invents a term — only drops.
    """
    if not name or not keywords:
        return keywords
    name_words = {w.lower() for w in name.split() if w}
    kept = [tok for tok in keywords.split(",")
            if not (tok.strip() and tok.strip().lower() in name_words)]
    return ",".join(kept)


def _fit_text_to_char_limit(text: str, max_chars: int) -> str:
    """Trim free-text prose to Apple's character cap WITHOUT inventing words —
    never edits or adds text, only drops from the end.

    Same rationale as _fit_keywords_to_byte_limit: an LLM cannot reliably count
    characters, so the repair loop regenerates a fresh promotionalText each
    attempt and lands over the cap by a DIFFERENT amount every time (observed in
    the wild: 211 -> 187 -> 249) instead of converging. Prompt-only length
    control is probabilistic; this makes the cap deterministic, exactly as the
    keyword byte-fit does for keywords.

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


def _fit_keywords_to_byte_limit(keywords: str, max_bytes: int) -> str:
    """Drops trailing comma-separated terms — never edits or invents a term —
    until the string fits Apple's UTF-8 byte cap.

    LLMs count UTF-8 bytes unreliably (non-ASCII chars cost 2-4 bytes each), so
    the repair loop kept regenerating a fresh keyword list each attempt and
    landing over the limit by a different amount every time instead of
    converging. This makes the 100-byte cap deterministic instead of
    probabilistic, the same way the normalizer node handles other
    mechanically-decidable fields.
    """
    if len(keywords.encode("utf-8")) <= max_bytes:
        return keywords
    terms = keywords.split(",")
    while terms and len(",".join(terms).encode("utf-8")) > max_bytes:
        terms.pop()
    return ",".join(terms)


def _validate_content(data, concept: dict | None = None) -> tuple[dict, Findings]:
    if not isinstance(data, dict):
        return {}, [semantic.Finding("agent1_content", "not_object", "expected a JSON object")]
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
    # promotionalText is free-form prose the model routinely overshoots and, like
    # keywords, cannot regenerate its way under the cap (211 -> 187 -> 249, never
    # converging). Fit it deterministically here — sentence-trim, never invent —
    # so a length overshoot never halts manufacture. description/whatsNew are NOT
    # auto-trimmed: description carries the appended purchase disclosure (cutting
    # it would drop legally-required terms) and both have a 4000-char budget the
    # model effectively never hits.
    # name and subtitle join it, and they are the expensive ones. A live deploy hit
    # "content.subtitle: 36 chars > 30 char limit" and paid 618.9s to regenerate the
    # ENTIRE 4000-character description because a 30-char field was six over. The
    # prompt has told the model to aim for 26 since day one (prompts.py) and it
    # wrote 36 anyway — character counting is not something an LLM does reliably, so
    # asking it more insistently only changes how often it is wrong, never whether.
    #
    # Trimming these two is also cheap in quality terms: the aggregator takes `name`
    # from the registered app_name, and Agent-4a rewrites `subtitle` from
    # SERP-verified terms, so both of Agent-1's values are fallbacks. A fallback
    # trimmed at a word boundary beats one that costs a full regeneration.
    for _field, _cap in (("promotionalText", limits.PROMOTIONAL_TEXT_MAX_CHARS),
                         ("name", limits.NAME_MAX_CHARS),
                         ("subtitle", limits.SUBTITLE_MAX_CHARS)):
        if isinstance(data.get(_field), str):
            data[_field] = _fit_text_to_char_limit(data[_field], _cap)
    for key, max_chars in _CONTENT_LIMITS.items():
        if isinstance(data.get(key), str):
            eff_max = max_chars - block_reserve if key == "description" else max_chars
            findings += semantic.check_curse_words(f"content.{key}", data[key])
            findings += semantic.check_char_limit(f"content.{key}", data[key], eff_max)
    if isinstance(data.get("keywords"), str):
        # Strip name-redundant terms first — it frees byte budget, so the
        # subsequent byte-fit drops fewer (if any) trailing terms.
        if isinstance(data.get("name"), str):
            data["keywords"] = _strip_name_redundant_keywords(data["keywords"], data["name"])
        data["keywords"] = _fit_keywords_to_byte_limit(data["keywords"], limits.KEYWORDS_MAX_BYTES)
        findings += semantic.check_curse_words("content.keywords", data["keywords"])
        findings += semantic.check_keywords_bytes("content.keywords", data["keywords"])
    findings += age_rating.validate_age_rating("content.ageRating", data.get("ageRating"))
    # Append only once findings are gathered on the model's own text. The append
    # is idempotent, so a repair-loop retry never stacks two blocks.
    if block and isinstance(data.get("description"), str):
        data["description"] = append_disclosure(data["description"], monetization)
    return data, findings


def make_agent1_content(client: LLMClient, max_attempts: int, temperature: float | None = None):
    async def node(state: "ManufactureState") -> dict:
        concept = state["concept"]
        value, feedback = await run_agent(
            client, "agent1_content", AGENT1_CONTENT, build_content_user(concept),
            temperature, max_attempts,
            lambda data: _validate_content(data, concept))
        if value is None:
            return {"findings": [semantic.Finding("agent1_content", "repair_exhausted", feedback or "")]}
        return {"content": value}
    return node
