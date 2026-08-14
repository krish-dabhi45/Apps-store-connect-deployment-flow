"""Capture an App Store Connect session from a human login, over CDP.

Why this shape (all verified 2026-08-14, not guessed):

- Chrome 136+ IGNORES --remote-debugging-port on the default profile — a
  deliberate anti-cookie-theft hardening (developer.chrome.com/blog/remote-debugging-port).
  This box runs Chrome 150, so the debug port only works against a NON-default
  --user-data-dir. We therefore drive a DEDICATED profile, never the user's daily
  one. The human logs in there once; the profile persists, so re-login happens
  only when Apple actually expires the session, not every run.

- No automated browser ever authenticates to idmsa.apple.com. A real human does
  the login + 2FA in a real Chrome window (real fingerprint), so there is no
  navigator.webdriver / HeadlessChrome tell for Apple to flag. We only READ the
  resulting cookies over CDP and hand them to the httpx-based IrisClient. The
  bot-detection surface for the create step is therefore nil.

- A human browser session outlives a scripted one. fastlane's maintainers
  document that the browser flow gets the long (~year) myacinfo expiry while a
  scripted spaceauth login on a 2FA account lasts hours (github.com/fastlane/
  fastlane#14301, discuss.circleci.com). Reusing the human session is both
  lower-risk and longer-lived.

CDP mechanics: GET http://127.0.0.1:<port>/json/version for the browser-level
webSocketDebuggerUrl, then one `Network.getAllCookies` call on that target
returns every cookie (including HttpOnly like myacinfo, and session cookies)
already decrypted by Chrome — no keyring, no v11/App-Bound-Encryption decrypt.

Output is the same storageState shape session.py's cookie_header() reads, so
nothing downstream changes.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import time
from pathlib import Path

import httpx
import websockets

from .chrome_session import session_status
from .session import SessionAuthUnavailable

# The presence of this HttpOnly auth cookie is how we know login+2FA completed;
# it is the cookie fastlane confirms "works with fastlane portals once injected".
_AUTH_COOKIE = "myacinfo"
_ASC_URL = "https://appstoreconnect.apple.com/login"
_CHROME_BINARIES = ("google-chrome", "google-chrome-stable", "chromium",
                    "chromium-browser")


def _chrome_binary() -> str:
    for name in _CHROME_BINARIES:
        path = shutil.which(name)
        if path:
            return path
    raise SessionAuthUnavailable(
        "no Chrome/Chromium binary found on PATH — install one, or fall back to "
        "the pasted-Cookie path")


def launch_debug_chrome(user_data_dir: str | Path, port: int) -> subprocess.Popen:
    """Start Chrome on a DEDICATED profile with the debug port open, pointed at
    the ASC login page. A dedicated --user-data-dir is mandatory on Chrome 136+;
    the default profile silently ignores the debug port."""
    prof = Path(user_data_dir)
    prof.mkdir(parents=True, exist_ok=True)
    # --remote-debugging-address defaults to loopback; keep it there so the port
    # is never reachable off-box. --no-first-run/--no-default-browser-check keep
    # the fresh profile from throwing setup dialogs in front of the login.
    argv = [
        _chrome_binary(),
        f"--user-data-dir={prof}",
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
        _ASC_URL,
    ]
    return subprocess.Popen(argv, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


async def _browser_ws_url(port: int, *, connect_timeout: float = 20.0) -> str:
    """Poll /json/version until Chrome's DevTools endpoint is up, returning the
    browser-level webSocketDebuggerUrl (the one target that can dump ALL cookies)."""
    deadline = time.monotonic() + connect_timeout
    async with httpx.AsyncClient(timeout=5.0) as http:
        while True:
            try:
                r = await http.get(f"http://127.0.0.1:{port}/json/version")
                if r.status_code == 200:
                    url = r.json().get("webSocketDebuggerUrl")
                    if url:
                        return url
            except httpx.HTTPError:
                pass
            if time.monotonic() >= deadline:
                raise SessionAuthUnavailable(
                    f"Chrome DevTools endpoint on port {port} did not come up — "
                    f"is the browser running with --remote-debugging-port={port} "
                    f"and a non-default --user-data-dir?")
            await asyncio.sleep(0.3)


async def _get_all_cookies(ws_url: str) -> list[dict]:
    """One CDP `Storage.getCookies` round-trip on the browser target. Returns
    Chrome's already-decrypted cookie records (name/value/domain/path/expires/
    httpOnly/secure/...).

    `Storage.getCookies` (not the older `Network.getAllCookies`, which Chrome
    150 no longer exposes on the browser target) with no browserContextId dumps
    cookies across the whole profile, HttpOnly and session cookies included."""
    async with websockets.connect(ws_url, max_size=None) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Storage.getCookies"}))
        while True:
            msg = json.loads(await ws.recv())
            if msg.get("id") == 1:
                if "error" in msg:
                    raise SessionAuthUnavailable(
                        f"CDP Storage.getCookies failed: {msg['error']}")
                return msg.get("result", {}).get("cookies", [])


def _is_apple_domain(domain: str) -> bool:
    # Dot-boundary match: apple.com and *.apple.com only. A plain endswith would
    # also match "notapple.com" and "apple.com.evil.com" is likewise rejected —
    # this filter decides which cookies get sent to Apple, so it must be exact.
    d = str(domain).lstrip(".")
    return d == "apple.com" or d.endswith(".apple.com")


def _apple_cookies(cookies: list[dict]) -> list[dict]:
    return [c for c in cookies if _is_apple_domain(c.get("domain", ""))]


def _to_storage_state(cookies: list[dict]) -> dict:
    """Map CDP cookies onto the storageState shape session.py reads. Keep the
    real per-cookie domain/path/expiry/flags (unlike the pasted-header path,
    which flattens everything to .apple.com) so the file is a faithful session."""
    out = []
    for c in cookies:
        out.append({
            "name": c["name"],
            "value": c["value"],
            "domain": c.get("domain", ".apple.com"),
            "path": c.get("path", "/"),
            "expires": c.get("expires", -1),
            "httpOnly": bool(c.get("httpOnly", False)),
            "secure": bool(c.get("secure", False)),
        })
    return {"cookies": out}


async def _await_login(port: int, *, login_timeout: float) -> list[dict]:
    """Poll cookies until the auth cookie appears (login+2FA done), or time out."""
    ws_url = await _browser_ws_url(port)
    deadline = time.monotonic() + login_timeout
    while True:
        apple = _apple_cookies(await _get_all_cookies(ws_url))
        if any(c["name"] == _AUTH_COOKIE for c in apple):
            return apple
        if time.monotonic() >= deadline:
            raise SessionAuthUnavailable(
                f"timed out after {login_timeout:.0f}s waiting for App Store "
                f"Connect login ({_AUTH_COOKIE} cookie never appeared)")
        await asyncio.sleep(2.0)


async def capture_session(
    out_path: str | Path,
    *,
    user_data_dir: str | Path,
    port: int = 9222,
    login_timeout: float = 300.0,
    launch: bool = True,
) -> int:
    """Open a dedicated-profile Chrome, wait for the human to finish login, then
    write the captured apple.com cookies to `out_path` as storageState. Returns
    the number of cookies written.

    launch=False attaches to an already-running debug Chrome instead of starting
    one (used by tests, and when the operator prefers to open the browser
    themselves).
    """
    proc = launch_debug_chrome(user_data_dir, port) if launch else None
    try:
        apple = await _await_login(port, login_timeout=login_timeout)
    finally:
        # Leave the browser open on success so the persistent profile keeps the
        # long-lived session for the next run; only reap it if we launched it and
        # the caller asked (kept simple: we detach, Chrome stays up for reuse).
        _ = proc
    state = _to_storage_state(apple)
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, indent=2))
    return len(state["cookies"])


# ---- 30-day device-trust refresh (no human, no 2FA) -----------------------
# The dedicated profile is the trust anchor. When a human logs in there ONCE and
# trusts the browser, Apple stores an HSA-2 device-trust token in the profile
# that is valid ~30 days. For that whole window the profile can re-mint a fresh
# App Store Connect session ON ITS OWN — reopening ASC silently exchanges the
# trust for a new short-lived `itctx` with no 2FA prompt. This is the difference
# between "re-login every ~8h" (itctx lifetime) and "log in once per ~30 days"
# (device-trust lifetime). We just relaunch the profile and read the refreshed
# cookies; we never automate idmsa login, so the bot-detection surface is the
# same nil as the interactive capture above.


async def _await_trusted_refresh(port: int, *, refresh_timeout: float) -> list[dict]:
    """Poll cookies from a relaunched trusted profile until Apple has re-minted a
    VALID session, then return the apple.com cookies.

    Unlike `_await_login`, this never waits on a human. It waits on
    `session_status` — the itctx-freshness check — not on the mere presence of
    `myacinfo`: a stale `myacinfo` left in the profile is exactly the state we
    are refreshing away from, so presence alone would falsely report success. A
    still-trusted profile goes valid within a few seconds. If nothing valid
    appears within `refresh_timeout`, the ~30-day device trust has lapsed and an
    interactive 2FA login is required — surfaced as SessionAuthUnavailable so the
    caller falls back to that.
    """
    ws_url = await _browser_ws_url(port)
    deadline = time.monotonic() + refresh_timeout
    reason = "no cookies read yet"
    while True:
        apple = _apple_cookies(await _get_all_cookies(ws_url))
        ok, reason = session_status(apple)
        if ok:
            return apple
        if time.monotonic() >= deadline:
            raise SessionAuthUnavailable(
                f"trusted-profile refresh produced no valid session in "
                f"{refresh_timeout:.0f}s ({reason}) — Apple's ~30-day device "
                f"trust has lapsed; an interactive 2FA login is required")
        await asyncio.sleep(1.5)


async def refresh_trusted_session(
    out_path: str | Path,
    *,
    user_data_dir: str | Path,
    port: int = 9222,
    refresh_timeout: float = 60.0,
    launch: bool = True,
) -> int:
    """Silently refresh the ASC session from the Apple-trusted dedicated profile —
    no human, no 2FA — and write it to `out_path`. Returns the cookie count.

    Works for the ~30 days that Apple's device trust on the profile lasts. Raises
    SessionAuthUnavailable if the profile is not (or is no longer) trusted, which
    is the signal to fall back to an interactive login.

    launch=False attaches to an already-running debug Chrome (tests, or when the
    operator opened the profile themselves) instead of starting one.
    """
    proc = launch_debug_chrome(user_data_dir, port) if launch else None
    try:
        apple = await _await_trusted_refresh(port, refresh_timeout=refresh_timeout)
    finally:
        # We launched this Chrome only to trigger the refresh; the trust lives in
        # the on-disk profile, not the process, so reaping it now is safe and
        # avoids piling up a browser per refresh. (Interactive capture leaves its
        # window open on purpose; this headless-style refresh does not need to.)
        if proc is not None:
            proc.terminate()
    state = _to_storage_state(apple)
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, indent=2))
    return len(state["cookies"])
