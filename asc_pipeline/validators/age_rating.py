"""Age Rating declaration — keys and enums verified against the ASC OpenAPI spec
(`AgeRatingDeclaration`, resources/openapi/latest.json).

13 content keys each take one of CONTENT_VALUES; 11 boolean keys are true/false.
These are the developer-declared questionnaire fields only — the computed/override
attributes (ageRatingOverride, kidsAgeBand, koreaAgeRatingOverride, ...) are not
declared by the content generator.
"""

from __future__ import annotations

from .semantic import Finding

CONTENT_VALUES = frozenset({"NONE", "INFREQUENT_OR_MILD", "FREQUENT_OR_INTENSE", "INFREQUENT", "FREQUENT"})

CONTENT_KEYS = (
    "alcoholTobaccoOrDrugUseOrReferences", "contests", "gamblingSimulated", "gunsOrOtherWeapons",
    "horrorOrFearThemes", "matureOrSuggestiveThemes", "medicalOrTreatmentInformation",
    "profanityOrCrudeHumor", "sexualContentGraphicAndNudity", "sexualContentOrNudity",
    "violenceCartoonOrFantasy", "violenceRealistic", "violenceRealisticProlongedGraphicOrSadistic",
)

BOOLEAN_KEYS = (
    "advertising", "ageAssurance", "gambling", "healthOrWellnessTopics", "lootBox",
    "messagingAndChat", "parentalControls", "socialMedia", "socialMediaAgeRestricted",
    "unrestrictedWebAccess", "userGeneratedContent",
)


def default_age_rating() -> dict:
    """All content keys NONE, all booleans false EXCEPT `advertising` — every
    fleet app embeds the ad SDK and displays third-party ads, so advertising
    defaults true; the rest are false for a typical utility/productivity app
    with none of the flagged content."""
    return {**{k: "NONE" for k in CONTENT_KEYS},
            **{k: False for k in BOOLEAN_KEYS}, "advertising": True}


def validate_age_rating(field: str, obj) -> list[Finding]:
    if not isinstance(obj, dict):
        return [Finding(field, "not_object", "ageRating must be an object")]
    findings: list[Finding] = []
    for k in CONTENT_KEYS:
        v = obj.get(k)
        if v not in CONTENT_VALUES:
            findings.append(Finding(f"{field}.{k}", "bad_enum", f"{v!r} not in {sorted(CONTENT_VALUES)}"))
    for k in BOOLEAN_KEYS:
        if not isinstance(obj.get(k), bool):
            findings.append(Finding(f"{field}.{k}", "not_bool", f"{k} must be a boolean"))
    return findings
