"""Manufacture agent graph (LangGraph) — the three locked agents, each driven by
a guardrail system prompt (manufacture/prompts.py) and enforced by a validator.

  START --fan out--> [Agent-1 Content] [Agent-2 Privacy] [Agent-3 Normalizer]
                          |                  |                 |
                          +--------- aggregate (join) ---------+ --> END

Each agent emits JSON, which is parsed and validated against the exact expected
shape. On a JSON-parse or validation failure the precise error is fed back and the
agent regenerates (repair loop); after max_attempts it HALTS (records a Finding,
never defaults). The aggregator joins all three plus passthrough into `Submission`.
"""

from __future__ import annotations

import logging
import operator
from typing import Annotated, Callable, Optional, Protocol, TypedDict

from langgraph.graph import END, START, StateGraph

from ..contracts.submission import LocalizedListing, Submission
from ..validators import age_rating, limits, normalize_rules, privacy_catalog, semantic
from .normalizer import normalize_fields
from .prompts import AGENT1_CONTENT, AGENT2_PRIVACY
from .yaml_io import YamlParseError, parse_json

log = logging.getLogger(__name__)

Findings = list[semantic.Finding]


class LLMClient(Protocol):
    async def generate(self, system_prompt: str, user_prompt: str,
                       repair_feedback: str | None = None,
                       temperature: float | None = None) -> str: ...


# ---- shared LLM+parse+validate+repair loop --------------------------------

async def _agent(client: LLMClient, name: str, system: str, user: str, temperature: float | None,
                 max_attempts: int, parse_validate: Callable[[object], tuple[object, Findings]]):
    """Returns (value, None) on success or (None, feedback) after exhausting attempts."""
    feedback: str | None = None
    for attempt in range(1, max_attempts + 1):
        log.info("%s repair-loop attempt %d/%d", name, attempt, max_attempts)
        raw = await client.generate(system, user, feedback, temperature=temperature)
        try:
            data = parse_json(raw)
        except YamlParseError as e:
            feedback = f"output was not valid JSON: {e}. Return only the JSON object, no fences."
            log.warning("%s attempt %d/%d: invalid JSON, will repair", name, attempt, max_attempts)
            continue
        value, findings = parse_validate(data)
        if not findings:
            log.info("%s attempt %d/%d: ok", name, attempt, max_attempts)
            return value, None
        feedback = "; ".join(f.message for f in findings)
        log.warning("%s attempt %d/%d: validation failed: %s", name, attempt, max_attempts, feedback)
    return None, feedback


# ---- Agent-1: Content -----------------------------------------------------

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
        data["keywords"] = _fit_keywords_to_byte_limit(data["keywords"], limits.KEYWORDS_MAX_BYTES)
        findings += semantic.check_curse_words("content.keywords", data["keywords"])
        findings += semantic.check_keywords_bytes("content.keywords", data["keywords"])
    findings += age_rating.validate_age_rating("content.ageRating", data.get("ageRating"))
    return data, findings


def make_agent1_content(client: LLMClient, max_attempts: int, temperature: float | None = None):
    async def node(state: "ManufactureState") -> dict:
        value, feedback = await _agent(
            client, "agent1_content", AGENT1_CONTENT, build_content_user(state["concept"]),
            temperature, max_attempts, _validate_content)
        if value is None:
            return {"findings": [semantic.Finding("agent1_content", "repair_exhausted", feedback or "")]}
        return {"content": value}
    return node


# ---- Agent-2: Privacy -----------------------------------------------------

def build_privacy_user(collected: list[dict]) -> str:
    lines = ["Declare EXACTLY these collected data facts, nothing more:"]
    for it in collected:
        lines.append(
            f"  - data: {it['data']!r}; purpose: {it['purpose']!r}; "
            f"linked to identity: {bool(it.get('linked_to_user'))}; "
            f"cross-party/broker sharing: {bool(it.get('used_for_tracking'))}")
    lines.append('If the list is empty, output {"dataTypes": []}.')
    return "\n".join(lines)


def _validate_privacy(data) -> tuple[list, Findings]:
    if not isinstance(data, dict) or not isinstance(data.get("dataTypes"), list):
        return [], [semantic.Finding("agent2_privacy", "shape", 'expected {"dataTypes": [...]}')]
    usages = data["dataTypes"]
    return usages, privacy_catalog.validate_data_usages("privacy", usages)


def make_agent2_privacy(client: LLMClient, max_attempts: int, temperature: float = 0.0):
    async def node(state: "ManufactureState") -> dict:
        privacy_in = state["concept"].get("privacy", {})
        collected = privacy_in.get("collected", []) if privacy_in.get("collects_data") else []
        if not collected:
            return {"privacy": []}
        value, feedback = await _agent(
            client, "agent2_privacy", AGENT2_PRIVACY, build_privacy_user(collected),
            temperature, max_attempts, _validate_privacy)
        if value is None:
            return {"findings": [semantic.Finding("agent2_privacy", "repair_exhausted", feedback or "")]}
        return {"privacy": value}
    return node


# ---- Field Normalizer (deterministic — no LLM) ----------------------------

async def normalizer_node(state: "ManufactureState") -> dict:
    """Formats already-decided business facts. Pure code, not an agent.

    Kept as a graph node so the fan-out shape is unchanged, but it makes no
    network call: every field is a mechanical transform of validated input. The
    same normalize_rules validator still runs, so a regression here is caught
    exactly where a bad LLM answer used to be.
    """
    value = normalize_fields(state["concept"])
    findings = normalize_rules.validate_normalized(value)
    if findings:
        return {"findings": findings}
    return {"normalized": value}


# ---- Aggregator -----------------------------------------------------------

class ManufactureState(TypedDict):
    concept: dict
    content: dict
    privacy: list
    normalized: dict
    findings: Annotated[Findings, operator.add]
    submission: Optional[dict]


def aggregator_node(state: ManufactureState) -> dict:
    if state["findings"]:
        return {"submission": None}
    content, normalized, c = state["content"], state["normalized"], state["concept"]
    copyright_val = normalized.get("copyright")
    if not copyright_val:
        return {"findings": [semantic.Finding("copyright", "missing",
                                              "Agent-3 produced null copyright (missing year or legal entity)")],
                "submission": None}
    cf = semantic.check_copyright_date("copyright", copyright_val)
    if cf:
        return {"findings": cf, "submission": None}
    try:
        listing = LocalizedListing(
            locale=c["locale"], name=content["name"], subtitle=content.get("subtitle", ""),
            description=content["description"], keywords=content.get("keywords", ""),
            promotionalText=content.get("promotionalText", ""), whatsNew=content.get("whatsNew", ""),
            marketingUrl=c.get("marketingUrl", ""), supportUrl=c.get("supportUrl", ""),
            privacyPolicyUrl=c.get("privacyPolicyUrl", ""),
            privacyChoicesUrl=c.get("privacyChoicesUrl", ""),
        )
        sub = Submission(
            bundle_id=c["bundle_id"], sku=c["sku"], versionString=c["versionString"],
            copyright=copyright_val, primaryCategory=c["primaryCategory"], listings=[listing],
            reviewNotes=content.get("reviewNotes", ""), ageRating=content["ageRating"],
            privacyUsages=state.get("privacy", []),
            releaseType=normalized["releaseType"],
            scheduledReleaseDate=normalized.get("scheduledReleaseDate"),
            territories=normalized.get("territories"),
            pricePoint=normalized.get("pricePoint"),
        )
    except Exception as e:  # cross-field / Pydantic guard — halt, never ship invalid
        return {"findings": [semantic.Finding("submission", "aggregate_invalid", str(e))],
                "submission": None}
    return {"submission": sub.model_dump()}


def build_graph(client: LLMClient, max_attempts: int = 3,
                content_temperature: float | None = None,
                privacy_temperature: float = 0.0):
    g = StateGraph(ManufactureState)
    g.add_node("agent1_content", make_agent1_content(client, max_attempts, content_temperature))
    g.add_node("agent2_privacy", make_agent2_privacy(client, max_attempts, privacy_temperature))
    g.add_node("normalizer", normalizer_node)
    g.add_node("aggregate", aggregator_node)
    for agent in ("agent1_content", "agent2_privacy", "normalizer"):
        g.add_edge(START, agent)
        g.add_edge(agent, "aggregate")
    g.add_edge("aggregate", END)
    return g.compile()


async def run_manufacture(client: LLMClient, concept: dict, max_attempts: int = 3,
                          content_temperature: float | None = None,
                          privacy_temperature: float = 0.0) -> dict:
    graph = build_graph(client, max_attempts, content_temperature, privacy_temperature)
    return await graph.ainvoke({
        "concept": concept, "content": {}, "privacy": [], "normalized": {},
        "findings": [], "submission": None,
    })
