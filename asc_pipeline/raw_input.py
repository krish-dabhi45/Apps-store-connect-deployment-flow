"""input.json contract.

The pipeline's single entrypoint document. A minimal input carries only what is
genuinely per-app — bundle_id, primary_category, the concept pitch, and the
privacy policy URL. Everything else has a fleet default baked in below, so an
omitted key is filled from a hardcoded constant, never computed at runtime and
never guessed by an LLM. The defaults are the fleet standard; override a key only
when a specific app diverges.

`content_rights_declaration` uses the exact ASC enum values verified in the
OpenAPI spec.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .validators.privacy_catalog import DATA_TYPE_NAMES, PURPOSE_NAMES

ContentRights = Literal["DOES_NOT_USE_THIRD_PARTY_CONTENT", "USES_THIRD_PARTY_CONTENT"]
Platform = Literal["IOS", "MAC_OS", "TV_OS", "VISION_OS"]
ReleaseType = Literal["MANUAL", "AFTER_APPROVAL", "SCHEDULED"]

_ALPHA3 = re.compile(r"^[A-Z]{3}$")

# Fleet defaults for keys the input may omit. One place to edit them.
# EDIT THIS to your registered legal entity — it is published in the App Store
# copyright notice verbatim. The normalizer keeps the year and reformats to
# "(c) 2026 <entity>. All rights reserved."; bump the year here each January
# (a future year makes Apple reject the build, so it cannot be auto-advanced).
DEFAULT_COPYRIGHT = "2026 Beetonz Infotech"
DEFAULT_VERSION_STRING = "1.0"
DEFAULT_LOCALE = "en-US"


class AppIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bundle_id: str                      # passthrough, never modified
    # SKU is account-unique, immutable once the app exists, and never shown to
    # customers, so we force it EQUAL to the bundle id (see the validator below).
    # Kept as an accepted field only so inputs that still carry a "sku" load; any
    # value here is overridden with bundle_id.
    sku: str = ""
    # Passthrough, not Agent-2-generated, despite the architecture diagram
    # listing "Primary/Secondary Category" under Agent-2: category placement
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
    version_string: str = Field(default=DEFAULT_VERSION_STRING, pattern=r"^\d+(\.\d+){0,2}$")
    copyright: str = DEFAULT_COPYRIGHT
    primary_locale: str = Field(default=DEFAULT_LOCALE, pattern=r"^[a-z]{2}(-[A-Z]{2})?$")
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

    @model_validator(mode="after")
    def _sku_equals_bundle_id(self) -> "AppIdentity":
        # SKU is always the bundle id — no divergence allowed. Any provided sku is
        # overridden, so the two can never drift apart.
        self.sku = self.bundle_id
        # A blank copyright (dashboard sends "" for an untouched field) must behave
        # like a missing one: the field default only fires on an absent key, so
        # coerce empty back to it, else normalize_copyright returns None and
        # manufacture halts on an input the operator simply left blank.
        if not self.copyright.strip():
            self.copyright = DEFAULT_COPYRIGHT
        return self


class ConceptSeed(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pitch: str = Field(min_length=1)    # what the app is; seeds all content generation
    features: list[str] = Field(default_factory=list)
    audience: str = ""
    tone: str = "clear, friendly"
    # What changed in THIS version, as plain facts ("added dark mode", "fixed
    # crash on export"). Apple requires a What's New entry on every version after
    # the first, and it must describe real changes — so it is sourced here, never
    # invented. Empty means a first release, which is the only case where an empty
    # whatsNew is correct.
    changelog: list[str] = Field(default_factory=list)


class LegalDeclarations(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Fleet defaults: the standard app uses no non-exempt encryption, no
    # third-party content, and ships from an account whose DSA trader status is
    # already confirmed. An app that diverges sets the key explicitly.
    # dsa_trader_status_confirmed is still gated in the input validator: an
    # explicit `false` blocks, because that is the account genuinely not being
    # confirmed. The default is the confirmed fleet, so the gate passes silently.
    uses_non_exempt_encryption: bool = False
    content_rights_declaration: ContentRights = "DOES_NOT_USE_THIRD_PARTY_CONTENT"
    dsa_trader_status_confirmed: bool = True


class Urls(BaseModel):
    model_config = ConfigDict(extra="forbid")
    marketing_url: str = ""
    support_url: str = ""
    # AppInfoLocalization attributes (spec-verified: privacyPolicyUrl and
    # privacyChoicesUrl live on appInfoLocalizations, per locale). Empty string
    # means "leave Apple's current value untouched" — the deploy plan omits
    # empty URLs so a blank input can never clear a URL already set in ASC.
    privacy_policy_url: str = ""
    # Defaults to privacy_policy_url — the standard app points both at the same
    # page. Set it explicitly only for an app with a separate choices page.
    privacy_choices_url: str = ""

    @model_validator(mode="after")
    def _choices_defaults_to_policy(self) -> "Urls":
        if not self.privacy_choices_url:
            self.privacy_choices_url = self.privacy_policy_url
        return self


class DeployOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    manual_submit: bool = True          # stop before creating the review submission
    # False by default so the App Privacy phase RUNS unless explicitly opted out:
    # publishing the fleet-standard label (privacy_catalog.STANDARD_PRIVACY_USAGES)
    # is mandatory on every deployment, so skipping it must be a deliberate,
    # visible choice in the input — never what an omitted `deploy` block does.
    # With no usable session the phase halts for a human rather than skipping,
    # which is exactly the guarantee: a deploy cannot complete label-less.
    skip_session: bool = False          # opt-OUT of the Iris App Privacy phase


class PrivacyItem(BaseModel):
    """One collected data type, in natural language. Agent-3 maps `data`/`purpose`
    to Apple catalog tokens; `linked_to_user`/`used_for_tracking` deterministically
    derive the dataProtections."""
    model_config = ConfigDict(extra="forbid")
    data: str = Field(min_length=1)     # e.g. "email address"
    purpose: str = Field(min_length=1)  # e.g. "analytics"
    linked_to_user: bool
    used_for_tracking: bool = False


class DataTypeUsage(BaseModel):
    """A deterministic App Privacy declaration that bypasses Agent-3 — it uses
    Apple's exact published data-type and purpose names and is pushed to Iris
    verbatim. Use this (not `collected`) when the privacy label must be exact,
    since privacy is legally load-bearing and an LLM guess is pure downside."""
    model_config = ConfigDict(extra="forbid")
    data_type: str                          # Apple name, e.g. "Device ID"
    linked_to_identity: bool
    used_for_tracking: bool = False
    purposes: list[str] = Field(default_factory=list)  # Apple purpose names

    @field_validator("data_type")
    @classmethod
    def _valid_data_type(cls, v: str) -> str:
        if v not in DATA_TYPE_NAMES:
            raise ValueError(f"data_type must be an Apple App Privacy data type, got {v!r}")
        return v

    @field_validator("purposes")
    @classmethod
    def _valid_purposes(cls, v: list[str]) -> list[str]:
        bad = [p for p in v if p not in PURPOSE_NAMES]
        if bad:
            raise ValueError(f"unknown Apple privacy purpose(s): {bad}")
        return v

    def to_apple(self) -> dict:
        """The camelCase shape push_session / privacy_catalog consume."""
        return {"dataType": self.data_type, "linkedToIdentity": self.linked_to_identity,
                "usedForTracking": self.used_for_tracking, "purposes": self.purposes}


class PrivacyInput(BaseModel):
    """IGNORED for the published App Privacy label — kept only so inputs written
    before the label was frozen still parse. The label is fleet policy: every
    deployment publishes exactly privacy_catalog.STANDARD_PRIVACY_USAGES (Device
    ID + Advertising Data tracking, Performance Data analytics), copied verbatim
    by plan.to_deploy_plan. Nothing here is unioned on top — per-app additions
    are what made the published label differ between apps."""
    model_config = ConfigDict(extra="forbid")
    collects_data: bool = False
    collected: list[PrivacyItem] = Field(default_factory=list)
    # Accepted, never pushed (see the class docstring).
    data_types: list[DataTypeUsage] = Field(default_factory=list)


class ReleaseInput(BaseModel):
    """When the version goes live once Apple approves it.

    Enum verified against the OpenAPI spec (AppStoreVersion.releaseType).
    MANUAL is the fleet default: an approved version waits in "Pending Developer
    Release" until a human presses Release in App Store Connect. Use
    AFTER_APPROVAL to go live the moment Apple approves, SCHEDULED to pin a date.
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
    (USA, GBR, IND). Leaving both fields unset means EVERY storefront, open to
    ones Apple adds later — the fleet default. Give `territories` to sell in a
    named subset instead. There is no "leave Apple's current availability
    alone" setting: a new app has no availability until the deploy creates one,
    so "untouched" meant "on sale nowhere".
    """

    model_config = ConfigDict(extra="forbid")
    # "every storefront, and open to ones Apple adds later"
    all_territories: bool = False
    territories: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _exactly_one_form(self) -> AvailabilityInput:
        if self.all_territories and self.territories:
            raise ValueError("set either all_territories or territories, not both")
        if not self.all_territories and not self.territories:
            self.all_territories = True      # fleet default: every storefront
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
    amount: str = Field(default="0.00", pattern=r"^\d+\.\d{2}$")   # free tier
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")


class Monetization(BaseModel):
    """In-app purchases and subscriptions sold INSIDE the app.

    Distinct from `price`, which is the app's own download price. This block
    drives the subscription disclosure appended to the description: Apple requires
    auto-renewable subscriptions to state price/period, renewal terms, and links
    to functional Terms and Privacy URLs (App Store Review Guideline 3.1.2), and
    it rejects metadata describing purchases the app does not actually offer
    (Guideline 2.3.1). So the block is emitted ONLY from what is declared here —
    never generated, never assumed.

    Leave it out entirely for an app with no in-app purchases and no disclosure
    is added.
    """

    model_config = ConfigDict(extra="forbid")
    # Auto-renewing subscription periods actually offered, e.g. ["Weekly", "Yearly"].
    subscription_plans: list[str] = Field(default_factory=list)
    # Non-renewing / consumable purchases, e.g. ["credit packs"].
    one_time_purchases: list[str] = Field(default_factory=list)
    # Required by Apple whenever auto-renewable subscriptions exist. Hard-blocked
    # in the input validator rather than defaulted — a placeholder or missing URL
    # here is a guaranteed rejection.
    terms_url: str = ""
    privacy_url: str = ""

    @property
    def has_subscriptions(self) -> bool:
        return bool(self.subscription_plans)

    @property
    def has_purchases(self) -> bool:
        return bool(self.subscription_plans or self.one_time_purchases)


_IAP_TYPES = {"CONSUMABLE", "NON_CONSUMABLE", "NON_RENEWING_SUBSCRIPTION"}
_SUB_PERIODS = {"ONE_WEEK", "ONE_MONTH", "TWO_MONTHS", "THREE_MONTHS", "SIX_MONTHS", "ONE_YEAR"}


class IapProduct(BaseModel):
    """A one-time in-app purchase that is actually CREATED and PRICED via the API
    (distinct from Monetization, which only drives disclosure text)."""
    model_config = ConfigDict(extra="forbid")
    name: str                              # display name, Apple hard cap 30 chars
    product_id: str                        # globally-unique product id
    type: str                              # CONSUMABLE / NON_CONSUMABLE / NON_RENEWING_SUBSCRIPTION
    price: str                             # customer price in base_territory, e.g. "1.99"

    @field_validator("type")
    @classmethod
    def _valid_type(cls, v: str) -> str:
        if v not in _IAP_TYPES:
            raise ValueError(f"iap type must be one of {sorted(_IAP_TYPES)}")
        return v


class SubscriptionProduct(BaseModel):
    """An auto-renewable subscription tier — created, made available, priced, and
    made SUBMITTABLE. Creating + pricing alone leaves Apple's subscription state
    at MISSING_METADATA, which cannot be added to a review submission; the
    localization (display_name + description) and review_screenshot below are
    what move it to READY_TO_SUBMIT."""
    model_config = ConfigDict(extra="forbid")
    name: str                              # reference name (internal), Apple hard cap 64 chars
    product_id: str
    period: str                            # ONE_WEEK / ONE_MONTH / ... / ONE_YEAR
    price: str
    # Customer-facing localization. display_name defaults to `name`; description is
    # required by Apple and hard-blocked in the input validator, never invented here.
    display_name: str = ""                 # Apple hard cap 30 chars
    description: str = ""                  # Apple hard cap 45 chars
    # Path on disk to the app's premium/paywall page screenshot shown to App
    # Review. Required by Apple, min 640x920 px.
    review_screenshot: str = ""

    @field_validator("period")
    @classmethod
    def _valid_period(cls, v: str) -> str:
        if v not in _SUB_PERIODS:
            raise ValueError(f"subscription period must be one of {sorted(_SUB_PERIODS)}")
        return v


class Products(BaseModel):
    """Real IAP + subscription products to create and price. Omit for none."""
    model_config = ConfigDict(extra="forbid")
    base_territory: str = "USA"            # territory whose price tier is matched
    in_app_purchases: list[IapProduct] = Field(default_factory=list)
    subscription_group: str = ""           # reference name; required if subscriptions present
    # Customer-facing group display name; defaults to the reference name. The
    # group stays incomplete (and every subscription in it MISSING_METADATA)
    # until it has one.
    subscription_group_name: str = ""
    subscriptions: list[SubscriptionProduct] = Field(default_factory=list)

    @model_validator(mode="after")
    def _group_required_for_subs(self) -> "Products":
        if self.subscriptions and not self.subscription_group.strip():
            raise ValueError("products.subscription_group is required when subscriptions are present")
        return self

    @property
    def any(self) -> bool:
        return bool(self.in_app_purchases or self.subscriptions)


# Human plan labels for the description disclosure, derived from the subscription
# period when the author gave real products but no monetization prose.
_PERIOD_LABEL = {
    "ONE_WEEK": "Weekly", "ONE_MONTH": "Monthly", "TWO_MONTHS": "Every 2 months",
    "THREE_MONTHS": "Every 3 months", "SIX_MONTHS": "Every 6 months", "ONE_YEAR": "Yearly",
}


def _plans_from_subscriptions(subs: list["SubscriptionProduct"]) -> list[str]:
    out: list[str] = []
    for s in subs:
        label = _PERIOD_LABEL.get(s.period, s.period)
        if label not in out:
            out.append(label)
    return out


# App Store screenshot display types (device size buckets). One appScreenshotSet
# per type per locale. iPhone 6.5" = 1242x2688; 6.7" = 1290x2796.
_SCREENSHOT_DISPLAY_TYPES = {
    "APP_IPHONE_67", "APP_IPHONE_65", "APP_IPHONE_61", "APP_IPHONE_58", "APP_IPHONE_55",
    "APP_IPHONE_47", "APP_IPAD_PRO_129", "APP_IPAD_PRO_3GEN_129", "APP_IPAD_PRO_3GEN_11",
    "APP_IPAD_105", "APP_IPAD_97",
}


class ScreenshotSetInput(BaseModel):
    """Screenshots for one device display type, in order. `files` are paths on disk;
    each must match the exact pixel size Apple requires for that display type."""
    model_config = ConfigDict(extra="forbid")
    display_type: str
    files: list[str] = Field(default_factory=list)

    @field_validator("display_type")
    @classmethod
    def _valid_display(cls, v: str) -> str:
        if v not in _SCREENSHOT_DISPLAY_TYPES:
            raise ValueError(f"display_type must be one of {sorted(_SCREENSHOT_DISPLAY_TYPES)}")
        return v


class MediaInput(BaseModel):
    """Screenshots to upload to the app's primary-locale version. Omit for none."""
    model_config = ConfigDict(extra="forbid")
    screenshots: list[ScreenshotSetInput] = Field(default_factory=list)

    @property
    def any(self) -> bool:
        return any(s.files for s in self.screenshots)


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
    # All legal fields now have fleet defaults, so an omitted `legal` block is the
    # standard declaration. Override the block only for an app that diverges.
    legal: LegalDeclarations = Field(default_factory=LegalDeclarations)
    urls: Urls = Field(default_factory=Urls)
    privacy: PrivacyInput = Field(default_factory=PrivacyInput)
    review: ReviewInfo = Field(default_factory=ReviewInfo)
    deploy: DeployOptions = Field(default_factory=DeployOptions)
    release: ReleaseInput = Field(default_factory=ReleaseInput)
    # An omitted `availability` SETS every storefront (availableInNewTerritories
    # =true). Give `availability.territories` to sell in a named subset instead.
    availability: AvailabilityInput = Field(default_factory=AvailabilityInput)
    # Defaults to the free tier (USA/0.00/USD). An omitted `price` now SETS the
    # app to free rather than leaving Apple's current price untouched — the fleet
    # default is a free download. Give a `price` block to sell it for money.
    price: PriceInput = Field(default_factory=PriceInput)
    # In-app purchases sold inside the app. Omit for an app that sells nothing
    # in-app; no subscription disclosure is then added to the description.
    monetization: Monetization = Field(default_factory=Monetization)
    # Real IAP + subscription products to create and price via the API.
    products: Products = Field(default_factory=Products)
    # Screenshots to upload to the primary-locale version.
    media: MediaInput = Field(default_factory=MediaInput)

    @model_validator(mode="after")
    def _sync_disclosure_from_products(self) -> "PipelineInput":
        # The description disclosure is built from `monetization`, but the products
        # actually created + priced live in `products`. If an input declares real
        # products but no monetization prose, derive it from the products so a
        # pushed purchase can NEVER ship without the Apple-required disclosure.
        # When monetization is already populated it stays the author's source of
        # truth (so file 11's hand-written block is untouched). Deriving
        # subscription_plans flips has_subscriptions on, which makes the input
        # validator enforce terms_url/privacy_url — the correct Apple gate.
        if self.products.any and not self.monetization.has_purchases:
            self.monetization.subscription_plans = _plans_from_subscriptions(self.products.subscriptions)
            self.monetization.one_time_purchases = [p.name for p in self.products.in_app_purchases]
        # The subscription disclosure's privacy link defaults to the app's own
        # privacy policy — the standard app uses the same URL for both.
        if not self.monetization.privacy_url:
            self.monetization.privacy_url = self.urls.privacy_policy_url
        return self
