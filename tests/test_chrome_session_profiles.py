"""Offline tests for multi-profile ASC session selection in chrome_session.

The logged-in App Store Connect session can live in any Chrome profile, not just
'Default'. These verify read_best_apple_session finds the freshest valid session
across profiles (so the pipeline stops falling through to a new browser + the 8h
login when a good session is already open elsewhere), and the apple-domain guard.
"""

import base64
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.execution.auth import chrome_session as cs
from asc_pipeline.execution.auth.session import SessionAuthUnavailable


def _itctx_value(hours_from_now: float) -> str:
    """An itctx cookie value whose embedded UTC `ex` is now +/- hours."""
    ex_epoch = time.time() + hours_from_now * 3600
    ex = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ex_epoch))
    head = base64.urlsafe_b64encode(json.dumps({"ex": ex}).encode()).decode().rstrip("=")
    return f"{head}|token|token"


def _session(itctx_hours):
    c = [{"name": "myacinfo", "value": "x", "domain": ".apple.com",
          "path": "/", "expires": -1, "httpOnly": True, "secure": True}]
    if itctx_hours is not None:
        c.append({"name": "itctx", "value": _itctx_value(itctx_hours),
                  "domain": ".apple.com", "path": "/", "expires": -1,
                  "httpOnly": False, "secure": True})
    return c


def _patch(monkey_profiles, per_profile):
    """Swap in fake profile enumeration + per-profile cookie reads; return a
    restore() to undo. Keeps these tests off the real Keychain/Chrome DB."""
    orig_profiles, orig_read = cs._profiles_with_cookies, cs.read_apple_cookies
    cs._profiles_with_cookies = lambda: list(monkey_profiles)
    cs.read_apple_cookies = lambda prof, *, key_cache=None: per_profile[prof]

    def restore():
        cs._profiles_with_cookies = orig_profiles
        cs.read_apple_cookies = orig_read
    return restore


def test_best_session_prefers_valid_profile_over_default():
    restore = _patch(["Default", "Profile 1"],
                     {"Default": _session(-1),        # expired 1h ago
                      "Profile 1": _session(5)})      # valid, 5h left
    try:
        prof, cookies, ok, reason = cs.read_best_apple_session(key_cache=None)
    finally:
        restore()
    assert prof == "Profile 1" and ok is True
    assert "valid session" in reason


def test_best_session_picks_freshest_when_all_expired():
    restore = _patch(["Default", "Profile 2"],
                     {"Default": _session(-3),        # expired 3h ago
                      "Profile 2": _session(-0.5)})   # expired 30m ago (fresher)
    try:
        prof, _, ok, reason = cs.read_best_apple_session(key_cache=None)
    finally:
        restore()
    assert prof == "Profile 2" and ok is False        # none valid, but the newest


def test_best_session_raises_when_no_apple_cookies_anywhere():
    restore = _patch(["Default"], {"Default": []})
    try:
        raised = None
        try:
            cs.read_best_apple_session(key_cache=None)
        except SessionAuthUnavailable as e:
            raised = e
    finally:
        restore()
    assert raised is not None and "no apple.com cookies" in str(raised)


def test_try_read_session_scans_when_profile_is_none():
    restore = _patch(["Default", "Work"],
                     {"Default": _session(None),      # myacinfo only, no itctx
                      "Work": _session(3)})           # valid
    try:
        cookies, ok, reason = cs._try_read_session(None, None)
    finally:
        restore()
    assert ok is True                                 # found the valid one in 'Work'


def test_recover_returns_immediately_when_logged_out():
    """No auth cookie anywhere == genuinely logged out: recover must NOT spend the
    settle window waiting for a flush that will never come."""
    import tempfile
    restore = _patch(["Default"], {"Default": []})
    out = tempfile.mktemp(suffix=".json")
    start = time.monotonic()
    try:
        ok = cs.recover(out, settle_timeout=5.0, settle_interval=0.1)
    finally:
        restore()
    assert ok is False
    assert time.monotonic() - start < 1.0        # returned fast, did not poll


def test_recover_rides_flush_lag_and_picks_up_refreshed_session():
    """Present-but-stale on the first read (old itctx died, login just done but not
    yet flushed) → recover polls and captures the fresh session once it lands."""
    import tempfile
    calls = {"n": 0}

    def fake_read(prof, *, key_cache=None):
        calls["n"] += 1
        # First few reads still show the stale (expired) session; then Chrome
        # flushes the freshly-minted one and it reads valid.
        return _session(-1) if calls["n"] < 4 else _session(5)

    orig_profiles, orig_read = cs._profiles_with_cookies, cs.read_apple_cookies
    cs._profiles_with_cookies = lambda: ["Default"]
    cs.read_apple_cookies = fake_read
    out = tempfile.mktemp(suffix=".json")
    try:
        ok = cs.recover(out, settle_timeout=5.0, settle_interval=0.05)
    finally:
        cs._profiles_with_cookies = orig_profiles
        cs.read_apple_cookies = orig_read
    assert ok is True
    hdr = json.loads(Path(out).read_text())
    assert any(c["name"] == "myacinfo" for c in hdr["cookies"])


def test_recover_settle_timeout_zero_is_read_once():
    """settle_timeout=0 preserves the old read-once behavior: a stale session is
    reported as a miss without any polling."""
    import tempfile
    restore = _patch(["Default"], {"Default": _session(-1)})  # present but expired
    out = tempfile.mktemp(suffix=".json")
    start = time.monotonic()
    try:
        ok = cs.recover(out, settle_timeout=0.0)
    finally:
        restore()
    assert ok is False
    assert time.monotonic() - start < 1.0


def test_apple_domain_boundary():
    assert cs._is_apple_domain(".apple.com")
    assert cs._is_apple_domain("idmsa.apple.com")
    assert cs._is_apple_domain("appstoreconnect.apple.com")
    assert not cs._is_apple_domain("notapple.com")    # the LIKE '%apple.com' trap
    assert not cs._is_apple_domain("apple.com.evil.com")
