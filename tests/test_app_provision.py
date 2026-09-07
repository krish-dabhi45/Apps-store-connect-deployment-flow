"""Offline tests for the app-creation path: the Iris JSON:API body builder, the
IrisClient transport, SessionAuth cookie extraction, and the ensure_app node's
find-or-create + read-back logic. No network, no live Apple ID."""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.execution.app_provision import ensure_app
from asc_pipeline.execution.auth.session import SessionAuth, SessionAuthUnavailable
from asc_pipeline.execution.iris_client import (
    IrisApiError,
    IrisClient,
    build_app_create_document,
)
from asc_pipeline.halt import PipelineHalt


# ---- body builder ---------------------------------------------------------

def test_body_builder_matches_iris_contract():
    doc = build_app_create_document(
        name="Acme Scan", bundle_id="com.acme.scan", sku="ACME-SCAN-1",
        primary_locale="en-US", platforms=["IOS"], version_string="1.0")
    attrs = doc["data"]["attributes"]
    # bundleId is a STRING attribute here (not a relationship linkage). companyName
    # is OMITTED when absent — Apple's Iris backend 500s on an explicit null, so a
    # None company_name must drop the key entirely, not send it as null.
    assert attrs == {"sku": "ACME-SCAN-1", "primaryLocale": "en-US",
                     "bundleId": "com.acme.scan"}
    # When a company name IS supplied, it is included.
    with_co = build_app_create_document(
        name="Acme Scan", bundle_id="com.acme.scan", sku="ACME-SCAN-1",
        primary_locale="en-US", platforms=["IOS"], version_string="1.0",
        company_name="Acme Inc.")["data"]["attributes"]
    assert with_co["companyName"] == "Acme Inc."
    rels = doc["data"]["relationships"]
    assert rels["appInfos"]["data"] == [{"type": "appInfos", "id": "${new-appInfo-id}"}]
    assert rels["appStoreVersions"]["data"] == [
        {"type": "appStoreVersions", "id": "${store-version-ios}"}]
    types = [r["type"] for r in doc["included"]]
    assert types == ["appStoreVersions", "appStoreVersionLocalizations",
                     "appInfos", "appInfoLocalizations"]
    # the app name lives in the included appInfoLocalizations resource
    loc = next(r for r in doc["included"] if r["type"] == "appInfoLocalizations")
    assert loc["attributes"] == {"locale": "en-US", "name": "Acme Scan"}
    ver = next(r for r in doc["included"] if r["type"] == "appStoreVersions")
    assert ver["attributes"] == {"platform": "IOS", "versionString": "1.0"}


def test_body_builder_emits_one_version_per_platform():
    doc = build_app_create_document(
        name="X", bundle_id="com.x.y", sku="SKU", primary_locale="en-US",
        platforms=["IOS", "MAC_OS"], version_string="2.1")
    refs = doc["data"]["relationships"]["appStoreVersions"]["data"]
    assert [r["id"] for r in refs] == ["${store-version-ios}", "${store-version-mac_os}"]
    platforms = [r["attributes"]["platform"] for r in doc["included"]
                 if r["type"] == "appStoreVersions"]
    assert platforms == ["IOS", "MAC_OS"]


# ---- IrisClient transport -------------------------------------------------

def test_iris_client_posts_apps_with_required_headers():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"data": {"type": "apps", "id": "app-777"}})

    client = IrisClient("myacinfo=abc; dqsid=xyz", base_url="https://mock",
                        transport=httpx.MockTransport(handler))

    async def run():
        app_id = await client.create_app(
            name="X", bundle_id="com.a.b", sku="SKU1", primary_locale="en-US",
            platforms=["IOS"], version_string="1.0")
        await client.aclose()
        return app_id

    assert asyncio.run(run()) == "app-777"
    assert seen["method"] == "POST"
    assert seen["path"] == "/apps"
    assert seen["headers"]["content-type"] == "application/vnd.api+json"
    assert seen["headers"]["accept"] == "application/vnd.api+json"
    assert seen["headers"]["x-csrf-itc"] == "[asc-ui]"
    assert "myacinfo=abc" in seen["headers"]["cookie"]
    assert seen["body"]["data"]["attributes"]["bundleId"] == "com.a.b"


def test_iris_client_raises_on_error_status():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"errors": [{"detail": "duplicate SKU"}]})

    client = IrisClient("c=1", base_url="https://mock",
                        transport=httpx.MockTransport(handler))

    async def run():
        try:
            await client.create_app(name="X", bundle_id="com.a.b", sku="dup",
                                    primary_locale="en-US", platforms=["IOS"],
                                    version_string="1.0")
            assert False, "expected IrisApiError"
        except IrisApiError as e:
            assert e.status == 409
        finally:
            await client.aclose()

    asyncio.run(run())


# ---- SessionAuth.cookie_header -------------------------------------------

def test_cookie_header_keeps_only_apple_cookies():
    state = {"cookies": [
        {"name": "myacinfo", "value": "AAA", "domain": ".apple.com"},
        {"name": "dqsid", "value": "BBB", "domain": "appstoreconnect.apple.com"},
        {"name": "tracker", "value": "NOPE", "domain": "ads.example.com"},
    ]}
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(state, fh)
        path = fh.name
    header = SessionAuth(storage_state_path=path).cookie_header()
    assert "myacinfo=AAA" in header
    assert "dqsid=BBB" in header
    assert "tracker" not in header


def test_cookie_header_unavailable_without_session():
    try:
        SessionAuth(storage_state_path=None).cookie_header()
        assert False, "expected SessionAuthUnavailable"
    except SessionAuthUnavailable:
        pass


def test_write_session_from_cookie_header_round_trips():
    """The iris-session command's core: a copied Cookie header becomes a session
    file that cookie_header() reads straight back."""
    from asc_pipeline.execution.auth.session import write_session_from_cookie_header

    with tempfile.TemporaryDirectory() as d:
        path = str(Path(d) / "nested" / "session.json")  # parent created on demand
        n = write_session_from_cookie_header("myacinfo=AAA; dqsid=BBB; itctx=CCC", path)
        assert n == 3
        header = SessionAuth(storage_state_path=path).cookie_header()
        assert header == "myacinfo=AAA; dqsid=BBB; itctx=CCC"


def test_write_session_rejects_empty_header():
    from asc_pipeline.execution.auth.session import write_session_from_cookie_header

    with tempfile.TemporaryDirectory() as d:
        try:
            write_session_from_cookie_header("   ;  ; ", str(Path(d) / "s.json"))
            assert False, "expected SessionAuthUnavailable"
        except SessionAuthUnavailable:
            pass


# ---- ensure_app node ------------------------------------------------------

class FakeAsc:
    def __init__(self, existing=None, after_create=None, bundle_registered=False):
        self.existing = existing
        self.after_create = after_create
        self.created = False
        self.find_calls = 0
        self.bundle_registered = bundle_registered
        self.bundle_registrations = []

    async def find_app_id(self, bundle_id):
        self.find_calls += 1
        return self.after_create if self.created else self.existing

    async def find_bundle_id_resource(self, identifier):
        return "bid-1" if self.bundle_registered else None

    async def register_bundle_id(self, identifier, name, platform, seed_id=None):
        self.bundle_registrations.append((identifier, name, platform))
        self.bundle_registered = True
        return "bid-new"


class FakeIris:
    def __init__(self, asc=None, fail=None):
        self.calls = []
        self._asc = asc
        self._fail = fail

    async def create_app(self, **kw):
        self.calls.append(kw)
        if self._fail:
            raise self._fail
        if self._asc:
            self._asc.created = True
        return "app-new"


_KW = dict(bundle_id="com.a.b", name="Working Title", sku="SKU",
           primary_locale="en-US", platform="IOS", version_string="1.0")


def test_existing_app_is_returned_without_creating():
    asc = FakeAsc(existing="app-1")
    iris = FakeIris(asc)
    assert asyncio.run(ensure_app(asc, iris, **_KW)) == "app-1"
    assert iris.calls == []  # never created


def test_missing_app_is_created_then_read_back():
    asc = FakeAsc(existing=None, after_create="app-new")
    iris = FakeIris(asc)
    assert asyncio.run(ensure_app(asc, iris, **_KW)) == "app-new"
    assert len(iris.calls) == 1
    assert iris.calls[0]["platforms"] == ["IOS"]
    assert iris.calls[0]["name"] == "Working Title"
    assert asc.find_calls == 2  # find (miss) + read-back (hit)
    # bundle id was registered first (app platform IOS -> BundleIdPlatform IOS)
    assert asc.bundle_registrations == [("com.a.b", "Working Title", "IOS")]


def test_already_registered_bundle_is_not_reregistered():
    asc = FakeAsc(existing=None, after_create="app-new", bundle_registered=True)
    iris = FakeIris(asc)
    assert asyncio.run(ensure_app(asc, iris, **_KW)) == "app-new"
    assert asc.bundle_registrations == []  # find hit -> no POST
    assert len(iris.calls) == 1


def test_missing_app_without_iris_halts_for_human():
    asc = FakeAsc(existing=None)
    try:
        asyncio.run(ensure_app(asc, None, **_KW))
        assert False, "expected PipelineHalt"
    except PipelineHalt as e:
        assert e.stage == "provision"


def test_create_requires_a_name():
    asc = FakeAsc(existing=None, after_create="app-new")
    iris = FakeIris(asc)
    kw = {**_KW, "name": ""}
    try:
        asyncio.run(ensure_app(asc, iris, **kw))
        assert False, "expected PipelineHalt"
    except PipelineHalt as e:
        assert e.stage == "provision"
    assert iris.calls == []  # never attempted without a name


def test_iris_error_surfaces_as_halt():
    asc = FakeAsc(existing=None)
    iris = FakeIris(asc, fail=IrisApiError(409, "duplicate"))
    try:
        asyncio.run(ensure_app(asc, iris, **_KW))
        assert False, "expected PipelineHalt"
    except PipelineHalt as e:
        assert e.stage == "provision"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")


async def _no_sleep(_seconds):
    return None


def test_a_created_app_carries_agent1s_researched_name_not_the_input_title():
    """input.app.name is the working title an operator types to get a record
    created; Agent-1 researches the name that should actually be on the store.
    Creating with the input title left the working title on the record whenever a
    run halted before PUSH_API, which is where the rename used to happen."""
    created = {}

    class Iris:
        async def create_app(self, **kw):
            created.update(kw)

    class Asc:
        async def find_app_id(self, bundle_id):
            return None if not created else "APP1"

        async def find_bundle_id_resource(self, bundle_id):
            return "BID1"

    async def run():
        loop = asyncio.get_running_loop()
        name_ready = loop.create_future()
        name_ready.set_result("Stride: Run Pace Coach")
        return await ensure_app(
            Asc(), Iris(), bundle_id="bz.stride.app", name="Stride",
            name_from_agent1=name_ready, sku="STRIDE1", primary_locale="en-US",
            platform="IOS", version_string="1.4.0", readback_attempts=2,
            readback_interval=0, sleep=_no_sleep)

    assert asyncio.run(run()) == "APP1"
    assert created["name"] == "Stride: Run Pace Coach", created


def test_a_failed_agent1_falls_back_to_the_input_name_instead_of_hanging():
    """The waiter is resolved on Agent-1's failure path too — an unresolved future
    would hang provisioning behind a failed agent, with no error to show for it."""
    created = {}

    class Iris:
        async def create_app(self, **kw):
            created.update(kw)

    class Asc:
        async def find_app_id(self, bundle_id):
            return None if not created else "APP1"

        async def find_bundle_id_resource(self, bundle_id):
            return "BID1"

    async def run():
        name_ready = asyncio.get_running_loop().create_future()
        name_ready.set_result(None)                     # Agent-1 produced no name
        return await ensure_app(
            Asc(), Iris(), bundle_id="bz.stride.app", name="Stride",
            name_from_agent1=name_ready, sku="STRIDE1", primary_locale="en-US",
            platform="IOS", version_string="1.4.0", readback_attempts=2,
            readback_interval=0, sleep=_no_sleep)

    assert asyncio.run(run()) == "APP1"
    assert created["name"] == "Stride"


def test_an_existing_app_never_waits_for_agent1():
    """The overlap between provisioning and manufacture is the whole point of
    running them concurrently. Only a create needs a name; a find must not block
    on an agent that is still researching."""
    class Asc:
        async def find_app_id(self, bundle_id):
            return "APP1"

    async def run():
        never = asyncio.get_running_loop().create_future()   # deliberately unresolved
        return await asyncio.wait_for(
            ensure_app(Asc(), None, bundle_id="bz.stride.app", name="Stride",
                       name_from_agent1=never, sku="S", primary_locale="en-US",
                       platform="IOS", version_string="1.4.0"),
            timeout=1.0)

    assert asyncio.run(run()) == "APP1"
