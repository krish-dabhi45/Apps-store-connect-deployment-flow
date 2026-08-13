"""input.json contract.

The pipeline's single entrypoint document. Legal declarations are REQUIRED with
NO defaults — a missing key raises a validation error (the "hard-block, never
default" principle). `content_rights_declaration` uses the exact ASC enum values
verified in the OpenAPI spec.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

ContentRights = Literal["DOES_NOT_USE_THIRD_PARTY_CONTENT", "USES_THIRD_PARTY_CONTENT"]
Platform = Literal["IOS", "MAC_OS", "TV_OS", "VISION_OS"]
ReleaseType = Literal["MANUAL", "AFTER_APPROVAL", "SCHEDULED"]

_ALPHA3 = re.compile(r"^[A-Z]{3}$")


class AppIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bundle_id: str                      # passthrough, never modified
    sku: str                            # passthrough, never modified
    # Passthrough, not Agent-1-generated, despite the architecture diagram
    # listing "Primary/Secondary Category" under Agent-1: category placement
    # has real business/legal consequences (wrong category = rejection or
    # mis-discovery), which is exactly the class of decision the rest of this
    # contract hard-blocks on rather than letting an LLM choose. Kept as a
    # required human input by deliberate choice. secondary_category does not
    # exist yet — add it here (still passthrough) if it's ever needed.
    primary_category: str               # value from the appCategories catalog
    # The diagram's CI/Build System node supplies this from an actual build
    # artifact; this pipeline has no CI integration, so it's a manually-typed
    # input like everything else here. Get it wrong and version_branch() in
    # deploy/handlers.py will create/reconcile the wrong AppStoreVersion.
    version_string: str = Field(pattern=r"^\d+(\.\d+){0,2}$")
    copyright: str
    primary_locale: str = Field(pattern=r"^[a-z]{2}(-[A-Z]{2})?$")
    platform: Platform = "IOS"
    # Provisional app name used ONLY when the app record must be created (it does
    # not yet exist in the account). App names are unique across the App Store and
    # capped at 30 chars. The generated store name from Agent-1 is reconciled onto
    # the record during deploy, so this is a working title, required (non-empty)
    # only for a brand-new app; ignored when the app already exists.
    name: str = Field(default="", max_length=30)
    # Team user-access level for the app (Full vs Limited). Apple's app-create call
    # does NOT accept this — user access is set through a separate roles step — so
    # it is recorded here for that step and deliberately NOT sent to Iris at
    # creation. Present so the input file can carry the business decision.
    user_access: Literal["FULL", "LIMITED"] | None = None


class ConceptSeed(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pitch: str = Field(min_length=1)    # what the app is; seeds all content generation
    features: list[str] = Field(default_factory=list)
    audience: str = ""
    tone: str = "clear, friendly"


class LegalDeclarations(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # REQUIRED, no defaults. Absent key => ValidationError (hard-block). An
    # explicit `false` is a valid answer; only silence is a block.
    uses_non_exempt_encryption: bool
    content_rights_declaration: ContentRights
    dsa_trader_status_confirmed: bool


class Urls(BaseModel):
    model_config = ConfigDict(extra="forbid")
    marketing_url: str = ""
    support_url: str = ""
    # AppInfoLocalization attributes (spec-verified: privacyPolicyUrl and
    # privacyChoicesUrl live on appInfoLocalizations, per locale). Empty string
    # means "leave Apple's current value untouched" — the deploy plan omits
    # empty URLs so a blank input can never clear a URL already set in ASC.
    privacy_policy_url: str = ""
    privacy_choices_url: str = ""


class DeployOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    manual_submit: bool = True          # stop before creating the review submission
    skip_session: bool = True           # skip the Iris privacy phase


class PrivacyItem(BaseModel):
    """One collected data type, in natural language. Agent-2 maps `data`/`purpose`
    to Apple catalog tokens; `linked_to_user`/`used_for_tracking` deterministically
    derive the dataProtections."""
    model_config = ConfigDict(extra="forbid")
    data: str = Field(min_length=1)     # e.g. "email address"
    purpose: str = Field(min_length=1)  # e.g. "analytics"
    linked_to_user: bool
    used_for_tracking: bool = False


class PrivacyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    collects_data: bool = False
    collected: list[PrivacyItem] = Field(default_factory=list)


class ReleaseInput(BaseModel):
    """When the version goes live once Apple approves it.

    Enum verified against the OpenAPI spec (AppStoreVersion.releaseType). MANUAL is
    the default because it is the only option that never publishes without a human
    acting — an unstated release decision must not surprise anyone.
    """

    model_config = ConfigDict(extra="forbid")
    release_type: ReleaseType = "MANUAL"
    # Required iff SCHEDULED, forbidden otherwise; YYYY-MM-DD.
    scheduled_release_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")

    @model_validator(mode="after")
    def _date_matches_release_type(self) -> ReleaseInput:
        if self.release_type == "SCHEDULED" and not self.scheduled_release_date:
            raise ValueError("release_type SCHEDULED requires scheduled_release_date (YYYY-MM-DD)")
        if self.release_type != "SCHEDULED" and self.scheduled_release_date:
            raise ValueError(
                f"scheduled_release_date is only valid with release_type SCHEDULED, "
                f"not {self.release_type}")
        return self


class AvailabilityInput(BaseModel):
    """Which storefronts sell the app.

    Territory codes are Apple's territory IDs — ISO 3166-1 alpha-3, uppercase
    (USA, GBR, IND). Leaving both fields unset means "don't touch availability",
    which is what the deploy phase does when it receives no territories.
    """

    model_config = ConfigDict(extra="forbid")
    # "every storefront, and open to ones Apple adds later"
    all_territories: bool = False
    territories: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _exactly_one_form(self) -> AvailabilityInput:
        if self.all_territories and self.territories:
            raise ValueError("set either all_territories or territories, not both")
        bad = [t for t in self.territories if not _ALPHA3.match(t)]
        if bad:
            raise ValueError(f"territories must be uppercase alpha-3 codes; got {bad}")
        return self


class PriceInput(BaseModel):
    """The app's own download price.

    `amount` is matched against Apple's price-point `customerPrice` as a Decimal,
    so it must be the exact tier amount. "0.00" is free — there is nothing
    free-specific about it, it is simply the zero tier.
    """

    model_config = ConfigDict(extra="forbid")
    base_territory: str = Field(default="USA", pattern=r"^[A-Z]{3}$")
    amount: str = Field(pattern=r"^\d+\.\d{2}$")
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")


class ReviewInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    contact_first_name: str = ""
    contact_last_name: str = ""
    contact_email: str = ""
    contact_phone: str = ""
    demo_account_required: bool = False
    demo_account_name: str = ""
    demo_account_password: str = ""


class PipelineInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    app: AppIdentity
    concept: ConceptSeed
    legal: LegalDeclarations
    urls: Urls = Field(default_factory=Urls)
    privacy: PrivacyInput = Field(default_factory=PrivacyInput)
    review: ReviewInfo = Field(default_factory=ReviewInfo)
    deploy: DeployOptions = Field(default_factory=DeployOptions)
    # Business decisions. Omitting `availability` or `price` leaves Apple's current
    # setting untouched — the pipeline never invents a territory list or a price.
    release: ReleaseInput = Field(default_factory=ReleaseInput)
    availability: AvailabilityInput = Field(default_factory=AvailabilityInput)
    price: PriceInput | None = None
