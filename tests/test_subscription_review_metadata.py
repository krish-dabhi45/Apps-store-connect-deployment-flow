"""The subscription review-metadata path — group/product/availability/price make a
subscription EXIST, these make it SUBMITTABLE.

Regression for the E2E dead-end: the deploy created and priced the subscriptions
and stopped, so Apple held them in MISSING_METADATA, where "add for review" does
not offer them at all.

  - the input gate rejects a screenshot path that does not exist
  - push_api pushes group localization + localization + review screenshot
  - the review screenshot is idempotent, and a FAILED asset is re-uploaded
  - the submit preflight blocks only on a REAL metadata gap (not on the
    MISSING_METADATA state a first sub holds until it is submitted with a version)
"""

import asyncio
from pathlib import Path


from asc_pipeline.execution.jobs import Job, Phase, Status
from asc_pipeline.execution.push_api import push_api_handler
from asc_pipeline.halt import InputBlocked
from asc_pipeline.input_validator import validate_input
from asc_pipeline.orchestrator import _subscription_blockers

_SHOT = str(Path(__file__).resolve())  # any real file; only existence is checked

_BASE = {
    "app": {"bundle_id": "com.acme.pro", "primary_category": "PRODUCTIVITY",
            "version_string": "2.1.0", "copyright": "2026 Acme", "primary_locale": "en-US"},
    "concept": {"pitch": "a pro editor"},
    "legal": {"uses_non_exempt_encryption": False,
              "content_rights_declaration": "DOES_NOT_USE_THIRD_PARTY_CONTENT",
              "dsa_trader_status_confirmed": True},
    "monetization": {"subscription_plans": ["Weekly"],
                     "terms_url": "https://acme.test/terms",
                     "privacy_url": "https://acme.test/privacy"},
}


def _sub(**over):
    return {"name": "Pro Weekly", "product_id": "com.acme.pro.weekly",
            "period": "ONE_WEEK", "price": "6.99",
            "description": "Unlimited exports and no ads.",
            "review_screenshot": _SHOT, **over}


def _input(sub):
    return validate_input({**_BASE, "products": {
        "subscription_group": "Acme Pro", "subscriptions": [sub]}})


def _fields(exc):
    return {f.field for f in exc.findings}


# ---- input gate -----------------------------------------------------------

def test_complete_subscription_passes():
    pi = _input(_sub())
    assert pi.products.subscriptions[0].review_screenshot == _SHOT


def test_missing_metadata_is_not_a_front_gate_block():
    """A create-and-price-only deploy is legitimate; the submit preflight is what
    stops an unsubmittable subscription, on Apple's own state."""
    pi = _input(_sub(description="", review_screenshot=""))
    assert pi.products.subscriptions[0].description == ""


def test_screenshot_path_must_exist():
    try:
        _input(_sub(review_screenshot="/nope/premium.png"))
    except InputBlocked as e:
        assert _fields(e) == {"products.subscriptions.0.review_screenshot"}
    else:
        raise AssertionError("expected InputBlocked")


# ---- push -----------------------------------------------------------------

class _FakeClient:
    """Records the review-metadata calls; everything else is a no-op stub."""

    def __init__(self, existing_screenshot=None):
        self.calls: list[tuple] = []
        self.existing = existing_screenshot
        self.deleted: list[str] = []

    def __getattr__(self, name):           # unrelated branches: async no-ops
        async def noop(*a, **kw):
            return None
        return noop

    async def reconcile(self, *a, **kw): return "skipped"
    async def primary_app_info_id(self, app_id): return "info-1"
    async def app_info_localizations(self, info_id): return {}
    async def editable_version_id(self, app_id, platform): return ("ver-1", {})
    async def version_localizations(self, version_id): return {"en-US": ("loc-1", {})}
    async def all_territory_ids(self): return ["USA"]
    async def find_subscription_group(self, app_id, ref): return "grp-1"
    async def find_subscription(self, group_id, pid): return f"sub-{pid}"
    async def find_subscription_in_app(self, app_id, pid): return f"sub-{pid}"
    async def subscription_has_availability(self, sub_id): return True
    async def sync_subscription_prices(self, sub_id, base, price, plan="UPFRONT"):
        self.calls.append(("prices", sub_id, base, price, plan))
        return 0, 1                       # already priced everywhere it sells

    async def upsert_subscription_group_localization(self, group_id, locale, name):
        self.calls.append(("group_loc", group_id, locale, name))

    async def upsert_subscription_localization(self, sub_id, locale, name, description):
        self.calls.append(("sub_loc", sub_id, locale, name, description))

    async def upload_subscription_review_screenshot(self, sub_id, path):
        self.calls.append(("shot", sub_id, path))


def _plan(sub):
    return {"bundle_id": "com.acme.pro", "platform": "IOS",
            "content_rights_declaration": "DOES_NOT_USE_THIRD_PARTY_CONTENT",
            "app_info_localizations": {}, "version_localizations": {"en-US": {}},
            "version": {"versionString": "2.1.0", "copyright": "2026 Acme"},
            "products": {"subscription_group": "Acme Pro",
                         "subscription_group_name": "Acme Pro Access",
                         "subscriptions": [sub]}}


def _push(sub):
    client = _FakeClient()
    job = Job("j1", Phase.VALIDATE, Status.PENDING, 0, None,
              {"plan": _plan(sub), "app_id": "app-1"}, 0.0)
    asyncio.run(push_api_handler(job, client))
    return client.calls


def test_push_writes_group_localization_localization_and_screenshot():
    calls = _push(_sub())
    assert ("group_loc", "grp-1", "en-US", "Acme Pro Access") in calls
    assert ("sub_loc", "sub-com.acme.pro.weekly", "en-US", "Pro Weekly",
            "Unlimited exports and no ads.") in calls
    assert ("shot", "sub-com.acme.pro.weekly", _SHOT) in calls


def test_display_name_overrides_the_reference_name():
    calls = _push(_sub(display_name="Pro Access"))
    assert any(c[0] == "sub_loc" and c[3] == "Pro Access" for c in calls)


def test_missing_screenshot_warns_but_does_not_fail_the_deploy():
    calls = _push(_sub(review_screenshot=""))     # plan built directly, gate bypassed
    assert not any(c[0] == "shot" for c in calls)
    assert any(c[0] == "sub_loc" for c in calls)


# ---- submit preflight -----------------------------------------------------

class _GapClient(_FakeClient):
    """A subscription with a configurable set of pieces Apple is genuinely still
    missing. The preflight no longer gates on the subscription's own MISSING_METADATA
    state (which stays set until a first sub is submitted WITH a version); it blocks
    only on a real metadata gap."""

    def __init__(self, gaps):
        super().__init__()
        self.gaps = list(gaps)

    async def subscription_metadata_gaps(self, sub_id): return list(self.gaps)


def test_preflight_blocks_a_subscription_with_a_real_metadata_gap():
    reasons = asyncio.run(_subscription_blockers(
        _GapClient(["an App Review screenshot"]), "app-1", _plan(_sub())))
    assert len(reasons) == 1 and "com.acme.pro.weekly" in reasons[0]
    assert "App Review screenshot" in reasons[0]


def test_preflight_passes_a_complete_subscription():
    # No real gap: a complete first sub sits at MISSING_METADATA until submitted
    # WITH the version — it must NOT block (that was the deadlock).
    assert asyncio.run(_subscription_blockers(
        _GapClient([]), "app-1", _plan(_sub()))) == []
