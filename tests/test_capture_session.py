"""Offline tests for CDP session capture: the apple.com cookie filter, the
storageState mapping (and its round-trip through SessionAuth.cookie_header), and
the actual CDP Storage.getCookies request framing — exercised against a local
websockets server so no real Chrome is needed. No network, no live Apple ID."""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

import websockets

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.execution.auth import capture_session as cs
from asc_pipeline.execution.auth.session import SessionAuth, SessionAuthUnavailable


# ---- apple.com filter -----------------------------------------------------

def test_apple_filter_keeps_every_apple_subdomain_and_drops_others():
    cookies = [
        {"name": "myacinfo", "domain": ".apple.com"},
        {"name": "dqsid", "domain": "appstoreconnect.apple.com"},
        {"name": "aidsp", "domain": "idmsa.apple.com"},
        {"name": "evil", "domain": "notapple.com"},
        {"name": "phish", "domain": "apple.com.evil.com"},
        {"name": "ga", "domain": ".google.com"},
    ]
    kept = {c["name"] for c in cs._apple_cookies(cookies)}
    assert kept == {"myacinfo", "dqsid", "aidsp"}


# ---- storageState mapping + round-trip ------------------------------------

def test_to_storage_state_preserves_domain_path_and_flags():
    st = cs._to_storage_state([
        {"name": "myacinfo", "value": "T", "domain": ".apple.com", "path": "/",
         "expires": 1e10, "httpOnly": True, "secure": True},
    ])
    assert st["cookies"] == [{
        "name": "myacinfo", "value": "T", "domain": ".apple.com", "path": "/",
        "expires": 1e10, "httpOnly": True, "secure": True}]


def test_captured_file_is_readable_by_cookie_header():
    st = cs._to_storage_state([
        {"name": "myacinfo", "value": "AUTH", "domain": ".apple.com"},
        {"name": "dqsid", "value": "S", "domain": "appstoreconnect.apple.com"},
        {"name": "other", "value": "Z", "domain": "example.com"},
    ])
    f = tempfile.mktemp(suffix=".json")
    Path(f).write_text(json.dumps(st))
    hdr = SessionAuth(None, f).cookie_header()
    assert "myacinfo=AUTH" in hdr and "dqsid=S" in hdr
    assert "other" not in hdr  # non-apple cookie is not sent


# ---- CDP request framing against a local websockets server ----------------

_FAKE_COOKIES = [
    {"name": "myacinfo", "value": "T", "domain": ".apple.com", "path": "/",
     "httpOnly": True, "secure": True},
    {"name": "geo", "value": "IN", "domain": ".apple.com", "path": "/"},
]


async def _fake_cdp(ws):
    """Minimal CDP browser target: answers Storage.getCookies with our cookies,
    and errors on the removed Network.getAllCookies (as Chrome 150 does)."""
    async for raw in ws:
        req = json.loads(raw)
        if req["method"] == "Storage.getCookies":
            await ws.send(json.dumps({"id": req["id"],
                                      "result": {"cookies": _FAKE_COOKIES}}))
        else:
            await ws.send(json.dumps({"id": req["id"], "error": {
                "code": -32601, "message": f"{req['method']} wasn't found"}}))


def test_get_all_cookies_speaks_storage_getcookies():
    async def run():
        async with websockets.serve(_fake_cdp, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            got = await cs._get_all_cookies(f"ws://127.0.0.1:{port}")
            assert [c["name"] for c in got] == ["myacinfo", "geo"]
    asyncio.run(run())


def test_get_all_cookies_surfaces_cdp_error():
    async def bad(ws):
        async for raw in ws:
            req = json.loads(raw)
            await ws.send(json.dumps({"id": req["id"], "error": {
                "code": -32601, "message": "'Storage.getCookies' wasn't found"}}))

    async def run():
        async with websockets.serve(bad, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            try:
                await cs._get_all_cookies(f"ws://127.0.0.1:{port}")
                assert False, "expected SessionAuthUnavailable"
            except SessionAuthUnavailable as e:
                assert "getCookies" in str(e)
    asyncio.run(run())


def test_browser_ws_url_times_out_when_no_debug_port():
    async def run():
        try:
            # nothing is listening on this port → fast timeout, clear message
            await cs._browser_ws_url(59999, connect_timeout=1.0)
            assert False, "expected SessionAuthUnavailable"
        except SessionAuthUnavailable as e:
            assert "did not come up" in str(e)
    asyncio.run(run())


# ---- freshness gate: never capture a dead session -------------------------

# A dead session: myacinfo present but long expired, no itctx. session_status
# falls back to myacinfo's own expiry and reports it stale — capturing this is
# exactly the "grabbed the old dead cookie" bug the gate exists to prevent.
_DEAD_COOKIES = [
    {"name": "myacinfo", "value": "OLD", "domain": ".apple.com", "path": "/",
     "expires": 100.0, "httpOnly": True, "secure": True},
]


def test_await_login_rejects_stale_session_and_times_out():
    """A dead myacinfo sitting in the profile must NOT be accepted as a login;
    _await_login waits for a VALID session and times out instead."""
    async def run():
        async with websockets.serve(_serve_cookies(_DEAD_COOKIES),
                                    "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            try:
                await cs._await_login(f"ws://127.0.0.1:{port}", login_timeout=0.5)
                assert False, "expected SessionAuthUnavailable"
            except SessionAuthUnavailable as e:
                assert "valid" in str(e).lower()
    asyncio.run(run())


def test_await_login_returns_on_fresh_valid_session():
    """A fresh, valid session is returned as soon as it appears."""
    async def run():
        async with websockets.serve(_serve_cookies(_TRUSTED_COOKIES),
                                    "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            got = await cs._await_login(f"ws://127.0.0.1:{port}", login_timeout=5.0)
            assert any(c["name"] == "myacinfo" for c in got)
    asyncio.run(run())


# ---- attach-to-running endpoint discovery ---------------------------------

def test_endpoint_to_ws_passes_through_ws_url():
    async def run():
        assert await cs._endpoint_to_ws("ws://host:1/dev") == "ws://host:1/dev"
    asyncio.run(run())


def test_endpoint_to_ws_reads_json_version_of_running_endpoint():
    """A live /json/version is resolved to its webSocketDebuggerUrl — this is how
    the capture attaches to an already-running debug Chrome instead of launching.
    Served by a stdlib HTTP server standing in for Chrome's DevTools endpoint."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (stdlib-mandated name)
            body = json.dumps(
                {"webSocketDebuggerUrl": "ws://127.0.0.1:1/browser"}).encode()
            self.send_response(200 if self.path == "/json/version" else 404)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):  # silence the test output
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        ws = asyncio.run(cs._endpoint_to_ws(f"127.0.0.1:{port}"))
        assert ws == "ws://127.0.0.1:1/browser"
    finally:
        srv.shutdown()


def test_endpoint_to_ws_returns_none_when_nothing_listening():
    async def run():
        assert await cs._endpoint_to_ws("127.0.0.1:59998", timeout=1.0) is None
    asyncio.run(run())


# ---- 30-day device-trust refresh -----------------------------------------

def _serve_cookies(cookies):
    """A fake CDP browser target that always answers Storage.getCookies with the
    given cookie list (the state a relaunched profile would expose)."""
    async def handler(ws):
        async for raw in ws:
            req = json.loads(raw)
            if req["method"] == "Storage.getCookies":
                await ws.send(json.dumps({"id": req["id"],
                                          "result": {"cookies": cookies}}))
            else:
                await ws.send(json.dumps({"id": req["id"], "error": {
                    "code": -32601, "message": f"{req['method']} wasn't found"}}))
    return handler


# A still-trusted profile re-mints these on reopening ASC: a live auth cookie
# plus the ASC session cookie. myacinfo far-future so session_status is valid.
_TRUSTED_COOKIES = [
    {"name": "myacinfo", "value": "AUTH", "domain": ".apple.com", "path": "/",
     "expires": 4102444800.0, "httpOnly": True, "secure": True},
    {"name": "dqsid", "value": "S", "domain": "appstoreconnect.apple.com",
     "path": "/", "expires": -1},
]
# Trust lapsed (~30 days): Apple serves the login form, so no myacinfo appears.
_UNTRUSTED_COOKIES = [
    {"name": "dslang", "value": "US-EN", "domain": ".apple.com", "path": "/",
     "expires": -1},
]


def test_refresh_trusted_session_writes_readable_session_without_human():
    """When the dedicated profile is still trusted, the refresh captures a valid
    session with no login step and writes a file cookie_header() can read."""
    async def run():
        async with websockets.serve(_serve_cookies(_TRUSTED_COOKIES),
                                    "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            ws = f"ws://127.0.0.1:{port}"

            async def fake_ws(_port, **_kw):
                return ws

            orig, cs._browser_ws_url = cs._browser_ws_url, fake_ws
            out = tempfile.mktemp(suffix=".json")
            try:
                n = await cs.refresh_trusted_session(
                    out, user_data_dir="/unused", port=port,
                    refresh_timeout=5.0, launch=False)
            finally:
                cs._browser_ws_url = orig
            assert n == 2
            hdr = SessionAuth(None, out).cookie_header()
            assert "myacinfo=AUTH" in hdr and "dqsid=S" in hdr
    asyncio.run(run())


def test_refresh_trusted_session_raises_when_device_trust_lapsed():
    """No valid session materializes (Apple showed a login form) → the refresh
    times out with a message that names the lapsed device trust, so the caller
    knows to fall back to an interactive login."""
    async def run():
        async with websockets.serve(_serve_cookies(_UNTRUSTED_COOKIES),
                                    "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            ws = f"ws://127.0.0.1:{port}"

            async def fake_ws(_port, **_kw):
                return ws

            orig, cs._browser_ws_url = cs._browser_ws_url, fake_ws
            try:
                try:
                    await cs.refresh_trusted_session(
                        tempfile.mktemp(suffix=".json"), user_data_dir="/unused",
                        port=port, refresh_timeout=0.5, launch=False)
                    assert False, "expected SessionAuthUnavailable"
                except SessionAuthUnavailable as e:
                    msg = str(e).lower()
                    assert "device" in msg and "trust" in msg
            finally:
                cs._browser_ws_url = orig
    asyncio.run(run())


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")
