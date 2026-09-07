"""Manufacture agent graph (LangGraph) — the locked agents, each driven by a
guardrail system prompt (generation/prompts.py) and enforced by a validator.

  START --fan out--> [Agent-1 Content] [Agent-3 Privacy] [Field Normalizer]
                            |                 |                  |
                            +--------- aggregate (join) ---------+ --> END

One provider, one model: both agents run on the NVIDIA client. Agent-1 writes
the whole listing — the three fields Apple ranks and the body copy — so there is
no second agent to reconcile with and no field owned in two places.

Each agent's own module (content_generator.py, privacy_mapper.py) runs its own
JSON parse/validate/repair loop via agent_loop.py.
"""

from __future__ import annotations

import operator
from typing import Annotated, Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from ..validators import normalize_rules, semantic
from .agent_loop import Findings, LLMClient
from .content_generator import make_agent1_content
from .field_normalizer import normalize_fields
from .privacy_mapper import make_agent3_privacy
from .submission import LocalizedListing, Submission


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
                                              "the Field Normalizer produced null copyright (missing year or legal entity)")],
                "submission": None}
    cf = semantic.check_copyright_date("copyright", copyright_val)
    if cf:
        return {"findings": cf, "submission": None}
    # Agent-1 writes these three as part of its one answer, and its validator has
    # already held them to Apple's caps. This is the belt-and-braces case of a
    # listing reaching here with a field missing and no Finding attached.
    if not all(content.get(f) for f in ("name", "subtitle", "keywords")):
        return {"findings": [semantic.Finding(
            "content", "missing",
            "no name/subtitle/keywords in Agent-1's answer")], "submission": None}
    try:
        listing = LocalizedListing(
            locale=c["locale"], name=content["name"], subtitle=content["subtitle"],
            description=content["description"], keywords=content["keywords"],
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
                privacy_temperature: float = 0.0,
                name_ready=None):
    g = StateGraph(ManufactureState)
    g.add_node("agent1_content", make_agent1_content(client, max_attempts, content_temperature,
                                                     name_ready))
    g.add_node("agent3_privacy", make_agent3_privacy(client, max_attempts, privacy_temperature))
    g.add_node("normalizer", normalizer_node)
    g.add_node("aggregate", aggregator_node)
    for agent in ("agent1_content", "agent3_privacy", "normalizer"):
        g.add_edge(START, agent)
        g.add_edge(agent, "aggregate")
    g.add_edge("aggregate", END)
    return g.compile()


async def run_manufacture(client: LLMClient, concept: dict, max_attempts: int = 3,
                          content_temperature: float | None = None,
                          privacy_temperature: float = 0.0,
                          name_ready=None) -> dict:
    graph = build_graph(client, max_attempts, content_temperature, privacy_temperature,
                        name_ready)
    return await graph.ainvoke({
        "concept": concept, "content": {}, "privacy": [], "normalized": {},
        "findings": [], "submission": None,
    })
