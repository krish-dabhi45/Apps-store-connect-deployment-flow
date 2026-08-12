"""Agent-1: Content — generates App Store listing text, driven by a guardrail
system prompt (generation/prompts.py) and enforced by a validator via the
shared repair loop (generation/agent_loop.py).
"""

from __future__ import annotations

from ..validators import age_rating, limits, semantic
from .agent_loop import Findings, LLMClient, run_agent
from .prompts import AGENT1_CONTENT

_CONTENT_LIMITS = {
    "name": limits.NAME_MAX_CHARS, "subtitle": limits.SUBTITLE_MAX_CHARS,
    "description": limits.DESCRIPTION_MAX_CHARS, "promotionalText": limits.PROMOTIONAL_TEXT_MAX_CHARS,
    "whatsNew": limits.WHATS_NEW_MAX_CHARS, "reviewNotes": limits.DESCRIPTION_MAX_CHARS,
}
_REQUIRED_CONTENT = ("name", "subtitle", "description", "keywords")


def build_content_user(concept: dict) -> str:
    return "\n".join([
        f"App pitch: {concept.get('pitch', '')}",
        f"Features: {', '.join(concept.get('features', []))}",
        f"Audience: {concept.get('audience', '')}",
        f"Tone: {concept.get('tone', '')}",
        f"Category: {concept.get('primaryCategory', '')}",
        "First release with no changelog — leave whatsNew empty.",
    ])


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


def _validate_content(data) -> tuple[dict, Findings]:
    if not isinstance(data, dict):
        return {}, [semantic.Finding("agent1_content", "not_object", "expected a JSON object")]
    findings: Findings = []
    for key in _REQUIRED_CONTENT:
        if not isinstance(data.get(key), str) or not data.get(key):
            findings.append(semantic.Finding(f"content.{key}", "missing", f"{key} missing or empty"))
    for key, max_chars in _CONTENT_LIMITS.items():
        if isinstance(data.get(key), str):
            findings += semantic.check_curse_words(f"content.{key}", data[key])
            findings += semantic.check_char_limit(f"content.{key}", data[key], max_chars)
    if isinstance(data.get("keywords"), str):
        # Strip name-redundant terms first — it frees byte budget, so the
        # subsequent byte-fit drops fewer (if any) trailing terms.
        if isinstance(data.get("name"), str):
            data["keywords"] = _strip_name_redundant_keywords(data["keywords"], data["name"])
        data["keywords"] = _fit_keywords_to_byte_limit(data["keywords"], limits.KEYWORDS_MAX_BYTES)
        findings += semantic.check_curse_words("content.keywords", data["keywords"])
        findings += semantic.check_keywords_bytes("content.keywords", data["keywords"])
    findings += age_rating.validate_age_rating("content.ageRating", data.get("ageRating"))
    return data, findings


def make_agent1_content(client: LLMClient, max_attempts: int, temperature: float | None = None):
    async def node(state: "ManufactureState") -> dict:
        value, feedback = await run_agent(
            client, "agent1_content", AGENT1_CONTENT, build_content_user(state["concept"]),
            temperature, max_attempts, _validate_content)
        if value is None:
            return {"findings": [semantic.Finding("agent1_content", "repair_exhausted", feedback or "")]}
        return {"content": value}
    return node
