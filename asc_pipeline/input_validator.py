"""Input Validator — the front gate. Runs on raw input.json before any LLM call
or job creation, so a bad input costs zero budget. It REJECTS; it never fixes or
defaults. A block short-circuits before a job row is ever created.
"""

from __future__ import annotations

import json
from pathlib import Path

from .halt import InputBlocked
from .raw_input import PipelineInput
from .validators.semantic import Finding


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
    # push_session_handler treats an empty privacy_usages list as an explicit
    # "collects nothing" declaration and PUBLISHES it (delete-all -> recreate ->
    # publish) whenever skip_session is False. That is correct for an input that
    # deliberately says collects_data: false, but would silently overwrite a
    # real, already-published App Privacy answer if the author simply forgot to
    # fill in `privacy` on a later run. Distinguish "explicit false" from
    # "omitted" from the raw JSON (Pydantic can't — both parse to the same
    # default) and hard-block the ambiguous case instead of guessing.
    if not pi.deploy.skip_session and "collects_data" not in (raw.get("privacy") or {}):
        findings.append(Finding(
            "privacy.collects_data", "missing",
            "required (true or false) when deploy.skip_session is false — the "
            "deploy session phase publishes App Privacy from this input, so "
            "leaving it out would either wipe a real published declaration or "
            "publish nothing by accident; set it explicitly, or set "
            "deploy.skip_session: true to leave ASC's existing App Privacy untouched"))
    # Apple requires auto-renewable subscriptions to link functional Terms and
    # Privacy URLs in the description (Review Guideline 3.1.2). Hard-block rather
    # than default: a missing or placeholder URL here is a guaranteed rejection,
    # and this is exactly the legal class this contract refuses to guess at.
    if pi.monetization.has_subscriptions:
        for field in ("terms_url", "privacy_url"):
            value = getattr(pi.monetization, field)
            if not value.strip():
                findings.append(Finding(
                    f"monetization.{field}", "missing",
                    f"{field} is required when the app sells auto-renewable "
                    f"subscriptions (Apple Review Guideline 3.1.2)"))
            elif not value.startswith(("http://", "https://")):
                findings.append(Finding(
                    f"monetization.{field}", "not_a_url",
                    f"{field} must be a real http(s) URL, got {value!r} — a "
                    f"placeholder in the description is rejected on review"))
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
        # The store display name is PINNED to the registered brand name, not
        # LLM-invented. Apple enforces global name uniqueness; a re-manufactured
        # generic name ("Private Web Browser") collides with another account and
        # 409s DUPLICATE.DIFFERENT_ACCOUNT. app.name is the unique brand the app
        # record was created under, so it always reconciles cleanly.
        "app_name": pi.app.name,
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
        # Drives whatsNew: present = update, empty = first release.
        "changelog": pi.concept.changelog,
        # Agent-1 is told purchases exist so it does not write its own terms;
        # the exact disclosure is appended deterministically from this object.
        "monetization": pi.monetization,
        "has_purchases": pi.monetization.has_purchases,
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
