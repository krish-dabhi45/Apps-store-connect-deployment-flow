"""Manufacture agent graph (LangGraph) — the locked agents, each driven by a
guardrail system prompt (generation/prompts.py) and enforced by a validator.

  START --fan out--> [Agent-1 Content] [Agent-2 Privacy] [Field Normalizer]
                            |                 |                 |
                            v                 |                 |
                     [Agent-4 ASO Keywords]   |                 |
                            |                 |                 |
                            v                 |                 |
                     [Agent-4a ASO Writer]    |                 |
                            |                 |                 |
                            +------- aggregate (join) ----------+ --> END

Agent-4 and its writer sub-agent hang off Agent-1 rather than off START because
they consume Agent-1's finished description. Agent-2 and the Normalizer keep
their own START edges, so only this one spur is sequential and the privacy /
normalizer work still hides under Agent-1's latency.

Each agent's own module (content_generator.py, privacy_mapper.py, aso_writer.py)
runs its JSON parse/validate/repair loop via agent_loop.py. The aggregator here
joins them plus passthrough into `Submission`, preferring the ASO writer's
name/subtitle/keywords over the ones Agent-1 guessed when the ASO spur produced
any — an ASO failure degrades to Agent-1's fields, it never halts the run.
"""

from __future__ import annotations

import operator
from typing import Annotated, Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from ..validators import normalize_rules, semantic
from .agent_loop import Findings, LLMClient
from .aso_keywords import AsoEngine, make_agent4_aso
from .aso_writer import make_agent4a_aso_writer
from .content_generator import make_agent1_content
from .field_normalizer import normalize_fields
from .privacy_mapper import make_agent2_privacy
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
    aso: list                 # Agent-4: SERP-verified ranked keyword rows ([] = none)
    aso_listing: dict         # Agent-4a: {name, subtitle, keywords} ({} = keep Agent-1's)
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
    # The ASO spur overrides exactly the three ranked fields and nothing else. It
    # is empty whenever ASO is disabled, the harvest came back dry, or the writer
    # exhausted its repair loop — in every one of those cases Agent-1's already
    # validated fields ship, which is precisely the behaviour before Agent-4 existed.
    aso = state.get("aso_listing") or {}
    try:
        listing = LocalizedListing(
            locale=c["locale"], name=aso.get("name") or c.get("app_name") or content["name"],
            subtitle=aso.get("subtitle") or content.get("subtitle", ""),
            description=content["description"], keywords=aso.get("keywords") or content.get("keywords", ""),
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
                aso: AsoEngine | None = None,
                aso_temperature: float | None = None,
                aso_client: LLMClient | None = None):
    """`aso=None` (the default) makes the ASO spur two no-op node traversals, so
    offline tests and ASO_ENABLED=0 runs keep the exact pre-Agent-4 wall clock."""
    g = StateGraph(ManufactureState)
    g.add_node("agent1_content", make_agent1_content(client, max_attempts, content_temperature))
    g.add_node("agent2_privacy", make_agent2_privacy(client, max_attempts, privacy_temperature))
    g.add_node("normalizer", normalizer_node)
    g.add_node("aso_keywords", make_agent4_aso(aso, client))
    # aso_client lets Agent-4a run on a cheaper/faster model than Agent-1: it copies
    # one entry from a pre-ranked shortlist, which is selection rather than reasoning.
    g.add_node("aso_writer", make_agent4a_aso_writer(aso_client or client, max_attempts,
                                                     aso_temperature))
    g.add_node("aggregate", aggregator_node)
    for agent in ("agent1_content", "agent2_privacy", "normalizer"):
        g.add_edge(START, agent)
    # Agent-2 and the Normalizer join directly; Agent-1 joins THROUGH the ASO spur.
    # aggregate is transitively downstream of Agent-1 either way, so it still waits
    # for `content` — no second agent1->aggregate edge is needed to guarantee that.
    for agent in ("agent2_privacy", "normalizer"):
        g.add_edge(agent, "aggregate")
    g.add_edge("agent1_content", "aso_keywords")
    g.add_edge("aso_keywords", "aso_writer")
    g.add_edge("aso_writer", "aggregate")
    g.add_edge("aggregate", END)
    return g.compile()


async def run_manufacture(client: LLMClient, concept: dict, max_attempts: int = 3,
                          content_temperature: float | None = None,
                          privacy_temperature: float = 0.0,
                          aso: AsoEngine | None = None,
                          aso_temperature: float | None = None,
                          aso_client: LLMClient | None = None) -> dict:
    graph = build_graph(client, max_attempts, content_temperature, privacy_temperature,
                        aso, aso_temperature, aso_client)
    return await graph.ainvoke({
        "concept": concept, "content": {}, "privacy": [], "normalized": {},
        "aso": [], "aso_listing": {}, "findings": [], "submission": None,
    })
