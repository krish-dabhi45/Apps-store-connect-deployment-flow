"""Shared LLM+parse+validate+repair loop used by every generation agent.

On a JSON-parse or validation failure the precise error is fed back and the
agent regenerates (repair loop); after max_attempts it returns (None, feedback)
so the caller can record a Finding instead of ever defaulting.
"""

from __future__ import annotations

import logging
from typing import Callable, Protocol

from ..validators import semantic
from .yaml_io import YamlParseError, parse_json

log = logging.getLogger(__name__)

Findings = list[semantic.Finding]


class LLMClient(Protocol):
    async def generate(self, system_prompt: str, user_prompt: str,
                       repair_feedback: str | None = None,
                       temperature: float | None = None) -> str: ...


async def run_agent(client: LLMClient, name: str, system: str, user: str, temperature: float | None,
                    max_attempts: int, parse_validate: Callable[[object], tuple[object, Findings]]):
    """Returns (value, None) on success or (None, feedback) after exhausting attempts."""
    feedback: str | None = None
    # Every distinct rule the model has already broken, kept for the life of the
    # loop. Sending only the CURRENT failure is what turns a two-rule fix into a
    # halt: a live run failed on a banned word, fixed it and under-spent
    # promotionalText, then fixed that and put the banned word back — three
    # generations at about four minutes each, and no listing at the end. The
    # model cannot honour a constraint it is no longer shown.
    resolved: dict[str, str] = {}
    for attempt in range(1, max_attempts + 1):
        log.info("%s repair-loop attempt %d/%d", name, attempt, max_attempts)
        raw = await client.generate(system, user, feedback, temperature=temperature)
        try:
            data = parse_json(raw)
        except YamlParseError as e:
            feedback = f"output was not valid JSON: {e}. Return only the JSON object, no fences."
            log.warning("%s attempt %d/%d: invalid JSON, will repair: %s",
                        name, attempt, max_attempts, e)
            continue
        value, findings = parse_validate(data)
        if not findings:
            log.info("%s attempt %d/%d: ok", name, attempt, max_attempts)
            return value, None
        failing = {f"{f.field}:{f.code}": f"{f.field}: {f.message}" for f in findings}
        # Name the field in the feedback. Several fields share the same limit
        # (name and subtitle are both 30 chars), so a bare "38 chars > 30 char
        # limit" leaves the model guessing which one to fix — and each wrong
        # guess costs a full regeneration.
        # Re-assert JSON-only here, not just on the parse-failure branch: a
        # reasoning model handed a bare list of field errors tends to "help" by
        # explaining the fix in prose (observed: attempt 1 rejected for length,
        # attempt 2 came back as non-JSON) instead of re-emitting the object.
        feedback = "; ".join(f"{f.field}: {f.message}" for f in findings)
        # Rules broken on an EARLIER attempt and fixed since. Repeating them keeps
        # the fix from being undone by the next rewrite, which is the whole reason
        # this loop used to run out of attempts on two independent problems.
        kept = [msg for key, msg in resolved.items() if key not in failing]
        if kept:
            feedback += (". Keep what you already fixed — these were rejected on an "
                         "earlier attempt and must not come back: " + "; ".join(kept))
        feedback += ". Return only the corrected JSON object, no prose or fences."
        resolved.update(failing)
        log.warning("%s attempt %d/%d: validation failed: %s", name, attempt, max_attempts, feedback)
    return None, feedback
