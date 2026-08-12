"""The architecture diagram's Output Validator: runs on the already-assembled
plan (Passthrough + CI version + Agent-1/2/3 outputs, joined in
execution/plan.py::to_deploy_plan), immediately before the Execution Layer
(push_api.py/push_session.py).

Diagram lists 4 Output Validator checks; 2 are covered here, 2 are
deliberately NOT implemented (not silently skipped — see below):
  - char/byte limits              -> check_char_limit / check_keywords_bytes
  - keyword-name redundancy       -> check_keyword_name_redundancy
  - enum values vs Apple's catalog -> already enforced earlier, inside each
    agent's own repair loop (age_rating.validate_age_rating for Agent-1,
    privacy_catalog.validate_data_usages for Agent-2, re-checked again in
    push_session_handler right before the Iris push); not duplicated here
    because the plan dict no longer carries the raw enum-bearing shape.
  - Bundle ID + Version + Build string match vs a real Xcode project ->
    NOT implemented. This pipeline's only input boundary is input.json;
    it has no filesystem access to an Xcode project or a signed build
    artifact to diff against. Would need a new `--xcode-project` input
    before this check could exist without guessing.
"""

from __future__ import annotations

from ..halt import HaltForHuman
from ..validators import limits, semantic
from .jobs import Job


class ValidationBlocked(HaltForHuman):
    """Invalid content found pre-push — a human must fix the input."""


async def validate_handler(job: Job) -> None:
    plan = job.payload["plan"]
    findings: list[semantic.Finding] = []
    if not plan.get("primary_category"):
        findings.append(semantic.Finding("primary_category", "missing", "no category"))
    for loc, a in plan["app_info_localizations"].items():
        findings += semantic.check_char_limit(f"{loc}.name", a["name"], limits.NAME_MAX_CHARS)
        findings += semantic.check_char_limit(f"{loc}.subtitle", a.get("subtitle", ""), limits.SUBTITLE_MAX_CHARS)
        findings += semantic.check_curse_words(f"{loc}.name", a["name"])
    for loc, a in plan["version_localizations"].items():
        findings += semantic.check_char_limit(f"{loc}.description", a["description"], limits.DESCRIPTION_MAX_CHARS)
        findings += semantic.check_keywords_bytes(f"{loc}.keywords", a.get("keywords", ""))
        findings += semantic.check_char_limit(f"{loc}.promotionalText", a.get("promotionalText", ""), limits.PROMOTIONAL_TEXT_MAX_CHARS)
        findings += semantic.check_char_limit(f"{loc}.whatsNew", a.get("whatsNew", ""), limits.WHATS_NEW_MAX_CHARS)
        name = plan["app_info_localizations"].get(loc, {}).get("name", "")
        findings += semantic.check_keyword_name_redundancy(f"{loc}.keywords", name, a.get("keywords", ""))
    if findings:
        raise ValidationBlocked("; ".join(f"{f.field}:{f.message}" for f in findings))
