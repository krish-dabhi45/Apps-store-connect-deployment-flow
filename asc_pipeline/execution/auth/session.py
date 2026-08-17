"""Session auth for Apple's private Iris/Olympus API (phase 3).

This module contains the ONE piece that is fully portable and verifiable offline
— Apple's hashcash proof-of-work — plus the session scaffold. The full SRP-6a +
PBKDF2 + interactive 2FA login cannot be exercised without a live Apple ID, so
`SessionAuth.ensure_authenticated()` raises `SessionAuthUnavailable` unless a
persisted Playwright storageState is supplied. The deploy runner turns that into
a human halt; phase 3 is skippable when privacy data is unchanged.

hashcash port (verified line-by-line against fastlane spaceship/hashcash.rb):
  header = "1:{bits}:{YYYYMMDDhhmmss}:{challenge}::{counter}"
  find the smallest counter making SHA1(header) start with `bits` zero bits.
  Apple deviations from the Hashcash spec: no Rand nonce; counter is the decimal
  string, not base-64.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path


class SessionAuthUnavailable(RuntimeError):
    pass


def make_hashcash(bits: int, challenge: str, *, now: float | None = None) -> str:
    date = time.strftime("%Y%m%d%H%M%S", time.localtime(now))
    counter = 0
    while True:
        header = f"1:{bits}:{date}:{challenge}::{counter}"
        if _leading_zero_bits(hashlib.sha1(header.encode("utf-8")).digest()) >= bits:
            return header
        counter += 1


def _leading_zero_bits(digest: bytes) -> int:
    n = 0
    for byte in digest:
        if byte == 0:
            n += 8
            continue
        for i in range(7, -1, -1):
            if (byte >> i) & 1:
                return n
            n += 1
        break
    return n


class SessionAuth:
    def __init__(self, apple_id: str | None = None, storage_state_path: str | None = None):
        self._apple_id = apple_id
        self._storage_state_path = storage_state_path

    @property
    def state_path(self) -> str | None:
        """The storageState path this session reads/writes — the same path a
        recovery helper (e.g. chrome_session.capture) must target to refresh
        what cookie_header() reads next."""
        return self._storage_state_path

    def ensure_authenticated(self) -> str:
        """Return the storageState path if a valid persisted session exists,
        else raise — an interactive 2FA login is required and cannot run headless."""
        p = self._storage_state_path
        if not p or not Path(p).is_file():
            raise SessionAuthUnavailable(
                "Iris session requires an interactive Apple ID 2FA login. "
                "Set APPLE_SESSION_STATE_PATH to a persisted Playwright storageState."
            )
        return p

    def cookie_header(self) -> str:
        """Build the `Cookie:` header string the Iris client needs from the
        persisted Playwright storageState. Same session as the privacy phase — no
        new auth mechanism. Raises SessionAuthUnavailable if no valid session file
        exists or it carries no apple.com cookies."""
        state = json.loads(Path(self.ensure_authenticated()).read_text())
        parts = [f"{c['name']}={c['value']}" for c in state.get("cookies", [])
                 if str(c.get("domain", "")).endswith("apple.com")]
        if not parts:
            raise SessionAuthUnavailable(
                "persisted storageState has no apple.com cookies — re-authenticate")
        return "; ".join(parts)


# ---- session capture (write side) -----------------------------------------
# There is no way to MINT an App Store Connect session headless — the login is
# behind Apple's interactive 2FA. But once a human is logged in to
# appstoreconnect.apple.com in any browser, the session already exists as cookies;
# these turn a copied `Cookie:` request header into the storageState file
# cookie_header() reads back, so app creation has a real, runnable path without a
# browser-automation dependency.

def storage_state_from_cookie_header(cookie_header: str) -> dict:
    """Parse a raw `Cookie:` header (`name=value; name2=value2`) into a
    Playwright-storageState-shaped dict. Every cookie is tagged domain
    `.apple.com` so cookie_header()'s apple.com filter keeps it; the Iris client
    concatenates them into one outbound header, so the exact per-cookie domain
    does not matter for sending."""
    cookies = []
    for part in cookie_header.split(";"):
        part = part.strip()
        name, sep, value = part.partition("=")
        if not sep or not name.strip():
            continue
        cookies.append({"name": name.strip(), "value": value.strip(),
                        "domain": ".apple.com", "path": "/"})
    return {"cookies": cookies}


def write_session_from_cookie_header(cookie_header: str, path: str | Path) -> int:
    """Write the session file to `path` from a copied Cookie header. Returns the
    number of cookies stored. Raises SessionAuthUnavailable if none parsed."""
    state = storage_state_from_cookie_header(cookie_header)
    if not state["cookies"]:
        raise SessionAuthUnavailable(
            "no cookies parsed — paste the full Cookie request header from a "
            "logged-in appstoreconnect.apple.com request (name=value; name2=value2)")
    p = Path(path)
    if p.parent != Path(""):
        p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, indent=2))
    return len(state["cookies"])
