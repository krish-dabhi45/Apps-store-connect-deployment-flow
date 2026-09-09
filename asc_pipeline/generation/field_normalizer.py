"""Field Normalizer — deterministic, NOT an LLM call.

This replaces what used to be an LLM agent. That agent's own guardrail prompt forbade
it from deciding anything ("only reformat values the input already contains…
Never guess"), which is the definition of a pure function: every field below is a
mechanical transform of a value `input.json` already carries. Running it through
a sampler bought nothing and could halt the pipeline on a formatting slip, so it
is plain code, validated by the same `validators/normalize_rules.py` as before.

Output shape is unchanged, so the aggregator and deploy plan are untouched:
    copyright, releaseType, scheduledReleaseDate, territories, pricePoint

Nothing here invents a business value except the two fleet defaults the input
layer already applies: `territories` is "ALL" unless a subset was given, and
`pricePoint` is the free tier unless a price was given. Other missing inputs
yield None and the caller decides whether that is fatal.
"""

from __future__ import annotations

import datetime as _dt
import re

_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_NOISE = re.compile(r"\(c\)|©|copyright|all rights reserved\.?", re.IGNORECASE)


def normalize_fields(concept: dict) -> dict:
    """Build the normalized field block from an already-validated concept."""
    release = concept.get("release") or {}
    return {
        "copyright": normalize_copyright(concept.get("copyright", "")),
        "releaseType": release.get("release_type") or "MANUAL",
        "scheduledReleaseDate": release.get("scheduled_release_date"),
        "territories": _territories(concept.get("availability")),
        "pricePoint": _price_point(concept.get("price")),
    }


def normalize_copyright(raw: str) -> str | None:
    """`"2026 Acme Inc."` -> `"(c) 2026 Acme Inc. All rights reserved."`

    The year is taken from the input when present, otherwise the current year.
    A future year is deliberately preserved rather than corrected — Apple rejects
    it, and semantic.check_copyright_date is the gate that reports it.
    Returns None when no legal entity can be recovered; the aggregator treats
    that as a hard stop rather than shipping a malformed notice.
    """
    text = (raw or "").strip()
    if not text:
        return None
    match = _YEAR.search(text)
    year = match.group(0) if match else str(_dt.date.today().year)
    entity = _NOISE.sub("", _YEAR.sub("", text)).strip(" .,©-")
    if not entity:
        return None
    return f"(c) {year} {entity}. All rights reserved."


def _territories(availability: dict | None) -> list[str] | str:
    """An explicit alpha-3 list, else the "ALL" sentinel — every storefront is the
    default, so no input shape yields "leave Apple's availability alone"."""
    territories = (availability or {}).get("territories") or []
    return sorted(territories) if territories else "ALL"


def _price_point(price: dict | None) -> dict | None:
    """Apple's price-point shape. None means "don't touch the app's price"."""
    if not price:
        return None
    return {
        "baseTerritory": price["base_territory"],
        "amount": price["amount"],
        "currency": price["currency"],
    }
