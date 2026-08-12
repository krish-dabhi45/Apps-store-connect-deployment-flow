"""Input Validator — the front gate. Runs on raw input.json before any LLM call
or job creation, so a bad input costs zero budget. It REJECTS; it never fixes or
defaults. A block short-circuits before a job row is ever created.
"""

from __future__ import annotations

import json
from pathlib import Path

from ..contracts.input import PipelineInput
from .semantic import Finding


class InputBlocked(Exception):
    def __init__(self, findings: list[Finding]):
        self.findings = findings
        super().__init__("; ".join(f"{f.field}: {f.message}" for f in findings))


def validate_input(raw: dict) -> PipelineInput:
    try:
        pi = PipelineInput.model_validate(raw)
    except Exception as e:  # missing legal key, bad enum, bad version pattern, etc.
        raise InputBlocked([Finding("input", "schema", str(e))]) from e

    findings: list[Finding] = []
    # DSA is account-level and gated by human verification — refuse if not confirmed.
    if not pi.legal.dsa_trader_status_confirmed:
        findings.append(Finding(
            "legal.dsa_trader_status_confirmed", "dsa_unconfirmed",
            "DSA trader status must be confirmed at account level before submission",
        ))
    if findings:
        raise InputBlocked(findings)
    return pi


def load_and_validate(path: str | Path) -> PipelineInput:
    return validate_input(json.loads(Path(path).read_text()))


def to_concept(pi: PipelineInput) -> dict:
    """Map validated input into the manufacture `concept` (identity + generation
    seeds + passthrough URLs)."""
    return {
        "bundle_id": pi.app.bundle_id,
        "sku": pi.app.sku,
        "versionString": pi.app.version_string,
        "copyright": pi.app.copyright,
        "primaryCategory": pi.app.primary_category,
        "locale": pi.app.primary_locale,
        "platform": pi.app.platform,
        "pitch": pi.concept.pitch,
        "features": pi.concept.features,
        "audience": pi.concept.audience,
        "tone": pi.concept.tone,
        "marketingUrl": pi.urls.marketing_url,
        "supportUrl": pi.urls.support_url,
        "privacyPolicyUrl": pi.urls.privacy_policy_url,
        "privacyChoicesUrl": pi.urls.privacy_choices_url,
        # For Agent-2 Privacy Mapper.
        "privacy": {
            "collects_data": pi.privacy.collects_data,
            "collected": [item.model_dump() for item in pi.privacy.collected],
        },
        # For the Field Normalizer (manufacture/normalizer.py). Passed through
        # verbatim — the normalizer reformats these, it never decides them.
        "release": pi.release.model_dump(),
        "availability": pi.availability.model_dump(),
        "price": pi.price.model_dump() if pi.price else None,
    }
