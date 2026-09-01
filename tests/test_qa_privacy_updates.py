"""QA suite for the two shipped updates:
  1. Diff-reconcile Iris push (replaces delete-all -> recreate) + 409 tracking skip.
  2. Fleet-standard App Privacy label change (Device ID not-linked; Analytics
     added to Device ID/Advertising Data; Third-Party Advertising added to
     Performance Data).
Every test drives the REAL production code; only the HTTP boundary is faked.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from asc_pipeline.execution import push_session
from asc_pipeline.execution.iris_client import IrisApiError, IrisClient
from asc_pipeline.validators import privacy_catalog as pc


# ---------------------------------------------------------------------------
# 1. The label itself — exact match to the spec the user dictated.
# ---------------------------------------------------------------------------
def test_label_matches_spec_exactly():
    by = {u["dataType"]: u for u in pc.STANDARD_PRIVACY_USAGES}
    assert set(by) == {"Device ID", "Advertising Data", "Performance Data"}

    # Device ID: Analytics + Third-Party Advertising, tracking, NOT linked.
    assert by["Device ID"]["purposes"] == ["Analytics", "Third-Party Advertising"]
    assert by["Device ID"]["usedForTracking"] is True
    assert by["Device ID"]["linkedToIdentity"] is False

    # Advertising Data: Analytics + Third-Party Advertising, tracking, linked.
    assert by["Advertising Data"]["purposes"] == ["Analytics", "Third-Party Advertising"]
    assert by["Advertising Data"]["usedForTracking"] is True
    assert by["Advertising Data"]["linkedToIdentity"] is True

    # Performance Data: Third-Party Advertising + Analytics, no tracking, not linked.
    assert by["Performance Data"]["purposes"] == ["Third-Party Advertising", "Analytics"]
    assert by["Performance Data"]["usedForTracking"] is False
    assert by["Performance Data"]["linkedToIdentity"] is False


def test_label_is_push_valid():
    assert pc.validate_data_usages("std", pc.STANDARD_PRIVACY_USAGES) == []


def test_every_name_resolves_to_a_token():
    # A name with no token would be silently dropped at push time.
    for u in pc.STANDARD_PRIVACY_USAGES:
        assert u["dataType"] in pc.CATEGORY_IDS
        for p in u["purposes"]:
            assert p in pc.PURPOSE_IDS


def test_label_expands_to_exact_iris_records():
    got = set(pc.usage_records(pc.STANDARD_PRIVACY_USAGES))
    assert got == {
        # Device ID — NOT linked, tracked, both purposes
        ("DEVICE_ID", "ANALYTICS", "DATA_NOT_LINKED_TO_YOU"),
        ("DEVICE_ID", "ANALYTICS", "DATA_USED_TO_TRACK_YOU"),
        ("DEVICE_ID", "THIRD_PARTY_ADVERTISING", "DATA_NOT_LINKED_TO_YOU"),
        ("DEVICE_ID", "THIRD_PARTY_ADVERTISING", "DATA_USED_TO_TRACK_YOU"),
        # Advertising Data — linked, tracked, both purposes
        ("ADVERTISING_DATA", "ANALYTICS", "DATA_LINKED_TO_YOU"),
        ("ADVERTISING_DATA", "ANALYTICS", "DATA_USED_TO_TRACK_YOU"),
        ("ADVERTISING_DATA", "THIRD_PARTY_ADVERTISING", "DATA_LINKED_TO_YOU"),
        ("ADVERTISING_DATA", "THIRD_PARTY_ADVERTISING", "DATA_USED_TO_TRACK_YOU"),
        # Performance Data — not linked, no tracking, both purposes
        ("PERFORMANCE_DATA", "ANALYTICS", "DATA_NOT_LINKED_TO_YOU"),
        ("PERFORMANCE_DATA", "THIRD_PARTY_ADVERTISING", "DATA_NOT_LINKED_TO_YOU"),
    }
    assert len(got) == 10
    # Device ID must NEVER emit a linked record after this change.
    assert not any(c == "DEVICE_ID" and prot == "DATA_LINKED_TO_YOU"
                   for c, _, prot in got)


def test_with_standard_is_the_floor():
    assert pc.with_standard(None) == pc.STANDARD_PRIVACY_USAGES
    assert pc.with_standard([]) == pc.STANDARD_PRIVACY_USAGES


def test_input_cannot_weaken_device_id():
    # An app declaring Device ID as not-tracked/not-linked must not downgrade the
    # standard: tracking stays True (OR), linked stays False (both False).
    merged = {u["dataType"]: u for u in pc.with_standard([
        {"dataType": "Device ID", "linkedToIdentity": False,
         "usedForTracking": False, "purposes": ["App Functionality"]}])}
    dev = merged["Device ID"]
    assert dev["usedForTracking"] is True
    assert dev["linkedToIdentity"] is False
    assert dev["purposes"] == ["Analytics", "Third-Party Advertising", "App Functionality"]


# ---------------------------------------------------------------------------
# 2. Iris client parser — real IrisClient over a mock transport.
# ---------------------------------------------------------------------------
def _client(handler):
    return IrisClient("COOKIE", base_url="https://x/iris/v1",
                      transport=httpx.MockTransport(handler))


def test_list_data_usages_parses_relationships_and_paginates():
    page1 = {
        "data": [{
            "id": "u1",
            "relationships": {
                "category": {"data": {"type": "appDataUsageCategories", "id": "DEVICE_ID"}},
                "purpose": {"data": {"type": "appDataUsagePurposes", "id": "ANALYTICS"}},
                "dataProtection": {"data": {"type": "x", "id": "DATA_USED_TO_TRACK_YOU"}},
            },
        }],
        "links": {"next": "https://x/iris/v1/apps/APP/dataUsages?cursor=2"},
    }
    page2 = {
        "data": [{
            # not-collected record: category & purpose relationships absent
            "id": "u2",
            "relationships": {
                "dataProtection": {"data": {"type": "x", "id": "DATA_NOT_COLLECTED"}},
            },
        }],
        "links": {},
    }

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=page2 if "cursor=2" in str(req.url) else page1)

    c = _client(handler)
    got = asyncio.run(c.list_data_usages("APP"))
    asyncio.run(c.aclose())
    assert got == [
        ("u1", ("DEVICE_ID", "ANALYTICS", "DATA_USED_TO_TRACK_YOU")),
        ("u2", (None, None, "DATA_NOT_COLLECTED")),  # absent rels -> None, no KeyError
    ]


def test_list_data_usages_handles_null_relationship_data():
    # Apple can send "relationships": {"purpose": {"data": null}} — must be None,
    # not a crash.
    body = {"data": [{"id": "u1", "relationships": {
        "category": {"data": {"id": "DEVICE_ID"}},
        "purpose": {"data": None},
        "dataProtection": {"data": {"id": "DATA_USED_TO_TRACK_YOU"}},
    }}], "links": {}}
    c = _client(lambda req: httpx.Response(200, json=body))
    got = asyncio.run(c.list_data_usages("APP"))
    asyncio.run(c.aclose())
    assert got == [("u1", ("DEVICE_ID", None, "DATA_USED_TO_TRACK_YOU"))]


# ---------------------------------------------------------------------------
# 3. Diff reconcile in _push_usages — real function, fake IrisClient.
# ---------------------------------------------------------------------------
class FakeIris:
    """Records deletes/creates/publish; scriptable delete/create failures."""
    def __init__(self, existing, delete_raises=None, create_raises=None):
        self._existing = existing            # [(id, triple)]
        self._delete_raises = delete_raises or {}   # id -> IrisApiError
        self._create_raises = create_raises or {}   # triple -> IrisApiError
        self.deleted, self.created, self.published = [], [], None

    def __call__(self, cookie):              # stands in for IrisClient(cookie)
        assert cookie == "COOKIE"
        return self

    async def list_data_usages(self, app_id):
        return list(self._existing)

    async def delete_data_usage(self, usage_id):
        if usage_id in self._delete_raises:
            raise self._delete_raises[usage_id]
        self.deleted.append(usage_id)

    async def create_data_usage(self, app_id, c, p, prot):
        if (c, p, prot) in self._create_raises:
            raise self._create_raises[(c, p, prot)]
        self.created.append((c, p, prot))

    async def data_usage_publish_state(self, app_id):
        return ("PS", False)

    async def set_data_usage_published(self, state_id, published=True):
        assert state_id == "PS"
        self.published = published

    async def aclose(self):
        pass


def _run_push(fake, records):
    real = push_session.IrisClient
    push_session.IrisClient = fake
    try:
        asyncio.run(push_session._push_usages("COOKIE", "APP", records))
    finally:
        push_session.IrisClient = real


def _err(status, detail):
    return IrisApiError(status, '{"errors": [{"detail": "%s"}]}' % detail)


def test_diff_creates_only_missing_deletes_only_extra():
    target = [
        ("DEVICE_ID", "ANALYTICS", "DATA_USED_TO_TRACK_YOU"),      # already exists -> keep
        ("DEVICE_ID", "ANALYTICS", "DATA_NOT_LINKED_TO_YOU"),      # missing -> create
    ]
    fake = FakeIris(existing=[
        ("keep", ("DEVICE_ID", "ANALYTICS", "DATA_USED_TO_TRACK_YOU")),
        ("stale", ("NAME", "APP_FUNCTIONALITY", "DATA_LINKED_TO_YOU")),  # not in target -> delete
    ])
    _run_push(fake, target)
    assert fake.deleted == ["stale"]
    assert fake.created == [("DEVICE_ID", "ANALYTICS", "DATA_NOT_LINKED_TO_YOU")]
    assert fake.published is True


def test_idempotent_resume_is_a_noop_diff():
    target = [("DEVICE_ID", "ANALYTICS", "DATA_USED_TO_TRACK_YOU")]
    fake = FakeIris(existing=[("u1", target[0])])
    _run_push(fake, target)
    assert fake.deleted == []
    assert fake.created == []
    assert fake.published is True   # still re-publishes


def test_409_tracking_delete_is_skipped_not_fatal():
    fake = FakeIris(
        existing=[("track", ("USER_ID", "THIRD_PARTY_ADVERTISING", "DATA_USED_TO_TRACK_YOU"))],
        delete_raises={"track": _err(409, "Your app indicates that you track users.")})
    _run_push(fake, [("DEVICE_ID", "ANALYTICS", "DATA_USED_TO_TRACK_YOU")])
    assert fake.deleted == []          # swallowed
    assert fake.created == [("DEVICE_ID", "ANALYTICS", "DATA_USED_TO_TRACK_YOU")]
    assert fake.published is True      # deploy still completes


def test_any_409_delete_is_skipped_not_fatal():
    # Apple refuses some deletes with 409s whose wording varies; any 409 delete is
    # skipped (an undeleted record only over-declares), never a halt.
    fake = FakeIris(
        existing=[("x", ("NAME", "APP_FUNCTIONALITY", "DATA_LINKED_TO_YOU"))],
        delete_raises={"x": _err(409, "Some other conflict.")})
    _run_push(fake, [("DEVICE_ID", "ANALYTICS", "DATA_USED_TO_TRACK_YOU")])
    assert fake.deleted == [] and fake.published is True


def test_500_delete_still_raises():
    fake = FakeIris(
        existing=[("x", ("NAME", "APP_FUNCTIONALITY", "DATA_LINKED_TO_YOU"))],
        delete_raises={"x": _err(500, "Your app indicates that you track users.")})
    with pytest.raises(IrisApiError):   # right message but wrong status -> not skipped
        _run_push(fake, [("DEVICE_ID", "ANALYTICS", "DATA_USED_TO_TRACK_YOU")])


def test_create_conflict_already_exists_is_success():
    # A create answered 409 "already exists" means the desired record is on the
    # label — success, not a halt.
    tr = ("DEVICE_ID", "ANALYTICS", "DATA_USED_TO_TRACK_YOU")
    fake = FakeIris(existing=[],
                    create_raises={tr: _err(409,
                        "A data usage with category DEVICE_ID, purpose ANALYTICS and "
                        "data protection DATA_USED_TO_TRACK_YOU already exists.")})
    _run_push(fake, [tr, ("DEVICE_ID", "ANALYTICS", "DATA_NOT_LINKED_TO_YOU")])
    assert fake.created == [("DEVICE_ID", "ANALYTICS", "DATA_NOT_LINKED_TO_YOU")]
    assert fake.published is True


def test_create_conflict_other_detail_still_raises():
    tr = ("DEVICE_ID", "ANALYTICS", "DATA_USED_TO_TRACK_YOU")
    fake = FakeIris(existing=[], create_raises={tr: _err(409, "Some other conflict.")})
    with pytest.raises(IrisApiError):
        _run_push(fake, [tr])


def test_live_failure_replay_missing_linkage_converges():
    """Regression for the observed live halt: Iris returned records WITHOUT
    relationship linkage, so every existing triple parsed (None, None, None) and
    the diff saw nothing as present. Two deletes succeeded, one was refused
    (tracking, 409), and the re-create of the kept record answered 409 'already
    exists'. The push must ride through all of it and publish."""
    kept = ("DEVICE_ID", "ANALYTICS", "DATA_USED_TO_TRACK_YOU")
    target = [kept,
              ("DEVICE_ID", "ANALYTICS", "DATA_NOT_LINKED_TO_YOU"),
              ("ADVERTISING_DATA", "ANALYTICS", "DATA_LINKED_TO_YOU")]
    fake = FakeIris(
        existing=[("u1", (None, None, None)),   # linkage missing on every record
                  ("u2", (None, None, None)),
                  ("u3", (None, None, None))],
        delete_raises={"u3": _err(409, "Your app indicates that you track users.")},
        create_raises={kept: _err(409,
            "A data usage with category DEVICE_ID, purpose ANALYTICS and data "
            "protection DATA_USED_TO_TRACK_YOU already exists.")})
    _run_push(fake, target)
    assert fake.deleted == ["u1", "u2"]                    # what Apple allowed
    assert kept not in fake.created                        # conflict -> present
    assert set(fake.created) == set(target) - {kept}       # the rest created
    assert fake.published is True                          # and it PUBLISHED


def test_stale_linked_device_id_gets_deleted_when_apple_allows():
    # The caloriestracker resume case: old label had Device ID LINKED. If Apple
    # permits the delete, it must be removed; the new not-linked rows are created.
    target = set(pc.usage_records(pc.STANDARD_PRIVACY_USAGES))
    fake = FakeIris(existing=[("old", ("DEVICE_ID", "ANALYTICS", "DATA_LINKED_TO_YOU"))])
    _run_push(fake, list(target))
    assert fake.deleted == ["old"]
    assert ("DEVICE_ID", "ANALYTICS", "DATA_NOT_LINKED_TO_YOU") in fake.created
    assert ("DEVICE_ID", "ANALYTICS", "DATA_LINKED_TO_YOU") not in fake.created
