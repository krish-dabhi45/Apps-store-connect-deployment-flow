"""The typed contract at every phase boundary.

Field NAMES are exactly Apple's ASC API attribute names (verified against
resources/openapi/latest.json):
  AppInfoLocalization:            name, subtitle, privacyPolicyUrl
  AppStoreVersionLocalization:    description, keywords, promotionalText,
                                  whatsNew, marketingUrl, supportUrl, locale
  AppStoreVersion:                versionString, copyright

Length limits come from limits.py (Apple docs), enums from spec.py (OpenAPI).
Manufacture emits `Submission`; Deploy consumes the same object.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator

from asc_pipeline.validators import limits


class LocalizedListing(BaseModel):
    """One locale's App Store listing (App Store Connect uses BCP-47 locale, e.g. en-US)."""

    model_config = ConfigDict(extra="forbid")

    locale: str = Field(pattern=r"^[a-z]{2}(-[A-Z]{2})?$")
    name: str = Field(max_length=limits.NAME_MAX_CHARS)
    subtitle: str = Field(default="", max_length=limits.SUBTITLE_MAX_CHARS)
    description: str = Field(max_length=limits.DESCRIPTION_MAX_CHARS)
    keywords: str = ""  # byte-limited, validated below (not a char max)
    promotionalText: str = Field(default="", max_length=limits.PROMOTIONAL_TEXT_MAX_CHARS)
    whatsNew: str = Field(default="", max_length=limits.WHATS_NEW_MAX_CHARS)
    marketingUrl: str = ""
    supportUrl: str = ""
    # AppInfoLocalization attributes (per-locale in ASC, same as name/subtitle).
    privacyPolicyUrl: str = ""
    privacyChoicesUrl: str = ""

    @field_validator("keywords")
    @classmethod
    def _keywords_within_byte_budget(cls, v: str) -> str:
        n = len(v.encode("utf-8"))
        if n > limits.KEYWORDS_MAX_BYTES:
            raise ValueError(f"keywords {n} bytes exceeds {limits.KEYWORDS_MAX_BYTES}-byte limit")
        return v


class Submission(BaseModel):
    """Complete, validated submission — the manufacture->deploy handoff object."""

    model_config = ConfigDict(extra="forbid")

    bundle_id: str        # passthrough, never modified
    sku: str              # passthrough, never modified
    versionString: str = Field(pattern=r"^\d+(\.\d+){0,2}$")
    copyright: str        # e.g. "2026 Acme Inc." — semantic.check_copyright_date applies
    primaryCategory: str  # value from the appCategories catalog (a live resource, not a static enum)
    listings: list[LocalizedListing] = Field(min_length=1)
    reviewNotes: str = ""             # Agent-1 output; goes to app review details
    ageRating: dict = Field(default_factory=dict)   # Agent-1 output; ageRatingDeclarations
    # Agent-2 output: name-based data usages {dataType, linkedToIdentity, usedForTracking, purposes[]}.
    # Mapped to live Iris catalog tokens and pushed in the deploy session phase.
    privacyUsages: list[dict] = Field(default_factory=list)
    # Agent-3 (normalizer) output.
    releaseType: str = "MANUAL"
    scheduledReleaseDate: str | None = None
    territories: list[str] | str | None = None
    pricePoint: dict | None = None
