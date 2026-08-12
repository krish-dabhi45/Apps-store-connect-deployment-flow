"""Agent-2: Privacy — maps already-audited data-collection facts to Apple's App
Privacy structure, driven by a guardrail system prompt (generation/prompts.py)
and enforced by a validator via the shared repair loop (generation/agent_loop.py).
"""

from __future__ import annotations

from ..validators import privacy_catalog, semantic
from .agent_loop import Findings, LLMClient, run_agent
from .prompts import AGENT2_PRIVACY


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
        value, feedback = await run_agent(
            client, "agent2_privacy", AGENT2_PRIVACY, build_privacy_user(collected),
            temperature, max_attempts, _validate_privacy)
        if value is None:
            return {"findings": [semantic.Finding("agent2_privacy", "repair_exhausted", feedback or "")]}
        return {"privacy": value}
    return node
