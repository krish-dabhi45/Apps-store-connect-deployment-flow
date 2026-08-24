"""Offline tests for the Keychain-prompt fixes in execution/auth/chrome_session.py.

No Keychain, no Chrome: `security` is stubbed and counted. These pin the two
things that turned one denied prompt into a stream of them.
"""

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.execution.auth import chrome_session as cs
from asc_pipeline.execution.auth.session import SessionAuthUnavailable


class Spy:
    """Stands in for `security find-generic-password`, counting invocations."""

    def __init__(self, deny=True, password=b"hunter2"):
        self.deny, self.password, self.calls = deny, password, 0
        self._real = subprocess.check_output

    def __enter__(self):
        subprocess.check_output = self._call
        cs.reset_key_cache()
        return self

    def __exit__(self, *exc):
        subprocess.check_output = self._real
        cs.reset_key_cache()

    def _call(self, cmd, *a, **k):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "security":
            self.calls += 1
            if self.deny:
                raise subprocess.CalledProcessError(1, cmd)
            return self.password
        return self._real(cmd, *a, **k)


def test_key_cache_path_is_absolute_not_cwd_relative():
    """It was "secrets/.chrome_safe_storage_key", which missed whenever the process
    ran from anywhere but the repo root — a dashboard-launched subprocess, a cron
    entry. A missed cache is a Keychain prompt, so the very thing that exists to
    prevent prompts was causing them."""
    p = Path(cs._DEFAULT_KEY_CACHE)
    assert p.is_absolute(), cs._DEFAULT_KEY_CACHE
    assert p.name == ".chrome_safe_storage_key"
    assert p.parent.name == "secrets"


def test_a_denied_keychain_is_asked_once_per_process_not_once_per_call():
    with Spy() as spy:
        for _ in range(25):
            try:
                cs._keychain_key(None)
            except SessionAuthUnavailable:
                pass
        assert spy.calls == 1, f"prompted {spy.calls} times"


def test_denial_is_remembered_across_every_profile_in_one_scan():
    """read_best_apple_session scans every Chrome profile and swallows the failure
    per profile, so an un-memoised denial cost one prompt PER PROFILE."""
    with Spy() as spy:
        cs._profiles_with_cookies_orig = cs._profiles_with_cookies
        cs._profiles_with_cookies = lambda: ["Default", "Profile 1", "Profile 2"]
        try:
            try:
                cs.read_best_apple_session(key_cache=None)
            except SessionAuthUnavailable:
                pass
        finally:
            cs._profiles_with_cookies = cs._profiles_with_cookies_orig
        assert spy.calls == 1, f"3 profiles caused {spy.calls} prompts"


def test_poll_loop_cannot_reprompt_on_every_tick():
    """_prompt_login_and_wait polls every 3s for up to 300s. Before the memo that
    was one prompt per profile per tick for the whole window."""
    with Spy() as spy:
        for _tick in range(40):
            try:
                cs._try_read_session(None, None)
            except SessionAuthUnavailable:
                pass
        assert spy.calls == 1, f"40 poll ticks caused {spy.calls} prompts"


def test_the_remembered_error_keeps_its_message():
    with Spy() as spy:
        first = second = None
        try:
            cs._keychain_key(None)
        except SessionAuthUnavailable as e:
            first = str(e)
        try:
            cs._keychain_key(None)
        except SessionAuthUnavailable as e:
            second = str(e)
        assert first and first == second
        assert "Chrome Safe Storage" in first
        assert "--cache-key" in first          # the message names a real flag
        assert spy.calls == 1


def test_cache_key_flag_exists_and_is_wired():
    """The error message tells the user to run --cache-key; it must be real."""
    import argparse
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.suppress(SystemExit):
        cs._main(["--help"])
    assert "--cache-key" in buf.getvalue()


def test_a_successful_lookup_is_also_asked_only_once():
    with Spy(deny=False) as spy:
        k1 = cs._keychain_key(None)
        k2 = cs._keychain_key(None)
        assert k1 == k2 and len(k1) == cs._KDF_KEYLEN
        assert spy.calls == 1


def test_reset_clears_both_the_key_and_the_remembered_denial():
    with Spy() as spy:
        for _ in range(3):
            with __import__("contextlib").suppress(SessionAuthUnavailable):
                cs._keychain_key(None)
        assert spy.calls == 1
        cs.reset_key_cache()          # e.g. the user just approved access
        with __import__("contextlib").suppress(SessionAuthUnavailable):
            cs._keychain_key(None)
        assert spy.calls == 2, "reset must allow exactly one more attempt"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")
