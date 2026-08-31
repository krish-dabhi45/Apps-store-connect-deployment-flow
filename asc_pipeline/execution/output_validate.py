"""The architecture diagram's Output Validator: runs on the already-assembled
plan (Passthrough + CI version + Agent-1/2/3 outputs, joined in
execution/plan.py::to_deploy_plan), immediately before the Execution Layer
(push_api.py/push_session.py).

Diagram lists 4 Output Validator checks; 2 are covered here, 2 are
deliberately NOT implemented (not silently skipped — see below):
  - char/byte limits              -> check_char_limit / check_keywords_bytes,
    on every manufactured string including reviewNotes. This is the last gate
    before Apple, so nothing may reach push over a cap regardless of which path
    assembled it (manufacture, resume, or the console importer).
  - model artifacts               -> check_llm_noise (em-dashes, smart quotes,
    chat-template control tokens, literal "\n"). Scrubbed at parse time by
    generation/yaml_io; asserted here.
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

import logging

from ..halt import HaltForHuman
from ..validators import limits, semantic
from .jobs import Job

log = logging.getLogger(__name__)


_VERSION_TEXT_FIELDS = ("description", "keywords", "promotionalText", "whatsNew")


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
    # reviewNotes shares the 4000-char cap and reaches Apple through
    # appStoreReviewDetails.notes. It was the one manufactured string with no gate
    # here — Agent-1 checks it, but a plan assembled by the console importer never
    # passes through Agent-1.
    notes = (plan.get("review_details") or {}).get("notes", "")
    findings += semantic.check_char_limit("review_details.notes", notes,
                                          limits.DESCRIPTION_MAX_CHARS)
    # Model artifacts — em-dashes, smart quotes, chat-template control tokens,
    # literal "\n" escapes. generation/yaml_io scrubs every parsed string through
    # semantic.scrub, so on the manufacture path this never fires; it is here for
    # values that were composed after parse time or came in through the importer.
    # Apple would publish any of them verbatim.
    for loc, a in plan["app_info_localizations"].items():
        for key in ("name", "subtitle"):
            findings += semantic.check_llm_noise(f"{loc}.{key}", a.get(key, ""))
    for loc, a in plan["version_localizations"].items():
        for key in _VERSION_TEXT_FIELDS:
            findings += semantic.check_llm_noise(f"{loc}.{key}", a.get(key, ""))
    if findings:
        raise ValidationBlocked("; ".join(f"{f.field}:{f.message}" for f in findings))
    _log_wasted_budget(plan)


# Everything below is a WARNING, never a halt. A thin listing ranks worse; it does
# not get rejected, and blocking a deploy over it would trade a real ship for a
# marginal one. The generation agents already fail their repair loop on these, so
# a warning here means the run degraded to a fallback — visible, not silent.
def _log_wasted_budget(plan: dict) -> None:
    for loc, a in plan["version_localizations"].items():
        info = plan["app_info_localizations"].get(loc, {})
        for f in (semantic.check_budget_use(f"{loc}.keywords", a.get("keywords", ""),
                                            limits.KEYWORDS_MIN_BYTES, limits.KEYWORDS_MAX_BYTES,
                                            unit="bytes")
                  + semantic.check_budget_use(f"{loc}.promotionalText", a.get("promotionalText", ""),
                                              limits.PROMOTIONAL_TEXT_MIN_CHARS,
                                              limits.PROMOTIONAL_TEXT_MAX_CHARS)
                  + semantic.check_budget_use(f"{loc}.subtitle", info.get("subtitle", ""),
                                              limits.SUBTITLE_MIN_CHARS, limits.SUBTITLE_MAX_CHARS)
                  # Apple indexes name + subtitle + keywords as one bag of words and
                  # builds query combinations across them, so a word in two of them
                  # is a ranking slot bought twice. Not fatal: the ASO writer
                  # deliberately keeps a duplicated keyword over an empty field.
                  + semantic.check_field_overlap(
                      {"name": info.get("name", ""), "subtitle": info.get("subtitle", ""),
                       "keywords": a.get("keywords", ""),
                       "promotionalText": a.get("promotionalText", "")}, prefix=f"{loc}.")):
            log.warning("output_validate: %s: %s", f.field, f.message)
