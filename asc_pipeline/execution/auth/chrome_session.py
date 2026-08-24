"""Extract an App Store Connect session from the user's *own* open Chrome, on disk.

macOS only. This is the "read the browser I already use" path — the opposite of
capture_session.py (which must launch a NEW Chrome with a debug port, because CDP
cannot attach to an already-running browser that wasn't started with the port).

Everything here was verified live against Chrome 151 on this machine, not guessed:

- Cookies live in a SQLite DB at
  ~/Library/Application Support/Google/Chrome/<Profile>/Cookies. Chrome keeps it
  open in WAL mode, so we COPY the DB (+ -wal/-shm sidecars) before reading — that
  both dodges the lock and picks up writes from a login that just happened.

- Each value is encrypted `v10` + AES-128-CBC. The key is PBKDF2-HMAC-SHA1 over
  the macOS Keychain password (service "Chrome Safe Storage", 1003 iters, salt
  b"saltysalt", 16-byte key); IV is 16 spaces. macOS cookies are NOT App-Bound
  Encrypted (that is Windows), so this one key decrypts everything.

- Chrome (~M130+) prepends a 32-byte SHA256(host_key) to the plaintext as an
  integrity tag. We strip it ONLY when it actually matches, so cookies written by
  an older Chrome (no prefix) are not silently truncated.

Output is the same storageState shape session.py.cookie_header() reads, written
atomically (tmp + os.replace) so an update can never leave a half-written file —
if anything fails, the previous good session file is left untouched.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from .session import SessionAuthUnavailable

# The HttpOnly auth cookie whose presence+freshness means login+2FA is complete.
# Same anchor capture_session.py uses. It is persistent (~1 year expiry), so it is
# always flushed to disk — unlike the session-scoped wosid/woinst.
_AUTH_COOKIE = "myacinfo"
_ASC_LOGIN_URL = "https://appstoreconnect.apple.com/login"

# macOS Chrome cookie-encryption constants (fixed by Chromium, verified on v151).
_KEYCHAIN_SERVICE = "Chrome Safe Storage"
_KDF_SALT = b"saltysalt"
_KDF_ITERATIONS = 1003
_KDF_KEYLEN = 16
_AES_IV = b" " * 16
# Chrome stores expires_utc as microseconds since 1601-01-01; this is the offset
# to the Unix epoch (1970-01-01) in seconds.
_CHROME_EPOCH_OFFSET = 11_644_473_600

_DEFAULT_STATE_PATH = "secrets/apple_storage_state.json"
# Repo root, from this file's location — NOT the working directory. The key cache
# used to be the relative "secrets/.chrome_safe_storage_key", which silently missed
# whenever the process ran from anywhere else (a dashboard-launched subprocess, a
# cron entry, `python -m asc_pipeline` from another folder). A missed cache is a
# Keychain prompt, so the path that exists purely to avoid prompting became the
# thing causing them.
_REPO_ROOT = Path(__file__).resolve().parents[3]
# Persistent cache for the derived AES key. pyenv/homebrew Python is ad-hoc signed,
# so macOS will NOT durably honor "Always Allow" for it — it re-prompts on every
# run. Caching the derived key to a 0600 file under gitignored secrets/ means the
# Keychain is touched ONCE, then never again until the file is deleted.
_DEFAULT_KEY_CACHE = str(_REPO_ROOT / "secrets" / ".chrome_safe_storage_key")


def _chrome_root() -> Path:
    return Path.home() / "Library" / "Application Support" / "Google" / "Chrome"


def _chrome_profile_dir(profile: str) -> Path:
    return _chrome_root() / profile


def _is_apple_domain(domain: str) -> bool:
    # Dot-boundary match: apple.com and *.apple.com only. The SQL `LIKE
    # '%apple.com'` that pre-filters rows also matches "notapple.com", and these
    # cookies get sent to Apple, so re-check the boundary here before trusting one.
    d = str(domain).lstrip(".")
    return d == "apple.com" or d.endswith(".apple.com")


def _profiles_with_cookies() -> list[str]:
    """Every Chrome profile dir that has a Cookies DB, 'Default' first. The
    logged-in App Store Connect session can live in any profile (work vs personal,
    'Profile 1', …), not just 'Default' — scanning all of them is what stops the
    pipeline from falling through to a fresh browser+login when a perfectly good
    session is already open under another profile."""
    root = _chrome_root()
    if not root.is_dir():
        return []
    names = [c.name for c in sorted(root.iterdir())
             if c.is_dir() and (c / "Cookies").is_file()]
    names.sort(key=lambda n: (n != "Default", n))  # Default first, then stable
    return names


def _require_macos() -> None:
    if sys.platform != "darwin":
        raise SessionAuthUnavailable(
            "chrome_session reads the macOS Chrome cookie store; this box is "
            f"{sys.platform}. Use capture_session (CDP) or the pasted-Cookie path.")


_KEY_CACHE: bytes | None = None
# A Keychain denial is memoised exactly like a success. Without this, one failed
# lookup was retried per Chrome profile per call — and read_best_apple_session
# scans every profile while _prompt_login_and_wait calls it every poll_interval
# (3s), so a single denied prompt turned into one prompt per profile every three
# seconds for the whole 300s login window.
_KEY_ERROR: Exception | None = None


def reset_key_cache() -> None:
    """Forget both the derived key and a remembered denial. For tests, and for a
    caller that has just had the user approve access and wants to retry."""
    global _KEY_CACHE, _KEY_ERROR
    _KEY_CACHE = _KEY_ERROR = None


def _read_cached_key(cache_file: Path) -> bytes | None:
    """Load the derived key from the on-disk cache, or None if absent/malformed.
    The file holds the 16-byte key as hex; anything else is treated as no cache."""
    try:
        raw = bytes.fromhex(cache_file.read_text().strip())
    except (OSError, ValueError):
        return None
    return raw if len(raw) == _KDF_KEYLEN else None


def _write_cached_key(cache_file: Path, key: bytes) -> None:
    """Persist the derived key as hex, owner-read/write only (0600)."""
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(cache_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key.hex())
    os.chmod(cache_file, 0o600)  # in case the file pre-existed with looser bits


def _keychain_key(cache_file: str | Path | None = None) -> bytes:
    """Return the AES key that decrypts Chrome's cookies.

    Order of preference, each level avoiding a Keychain prompt where possible:
      1. in-process memory (set once per run — the poll loop reuses it);
      2. the on-disk cache file, if `cache_file` is given and valid;
      3. the macOS Keychain ('Chrome Safe Storage') — the ONE step that prompts.
         The derived key is then written back to `cache_file` so no later run
         (this one or a future one) has to prompt again.

    Caching is what actually stops the "asks for the password again and again":
    ad-hoc-signed Python cannot be granted a durable 'Always Allow', so without a
    cache every fresh `python` process re-prompts.
    """
    global _KEY_CACHE, _KEY_ERROR
    if _KEY_CACHE is not None:
        return _KEY_CACHE
    if _KEY_ERROR is not None:
        raise _KEY_ERROR          # asked once, was refused; do not ask again
    cache = Path(cache_file) if cache_file else None
    if cache is not None:
        cached = _read_cached_key(cache)
        if cached is not None:
            _KEY_CACHE = cached
            return _KEY_CACHE
    try:
        pw = subprocess.check_output(
            ["security", "find-generic-password", "-ws", _KEYCHAIN_SERVICE],
            timeout=60,
        ).strip()
    except subprocess.CalledProcessError as exc:
        _KEY_ERROR = SessionAuthUnavailable(
            "could not read the Chrome key from Keychain (denied, or Chrome not "
            "installed). Approve the 'Chrome Safe Storage' access prompt, or run "
            "`python -m asc_pipeline.execution.auth.chrome_session --cache-key` "
            "once to store it.")
        raise _KEY_ERROR from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        _KEY_ERROR = SessionAuthUnavailable(f"Keychain lookup failed: {exc}")
        raise _KEY_ERROR from exc
    if not pw:
        _KEY_ERROR = SessionAuthUnavailable("Keychain returned an empty Chrome key")
        raise _KEY_ERROR
    _KEY_CACHE = PBKDF2HMAC(
        algorithm=hashes.SHA1(), length=_KDF_KEYLEN, salt=_KDF_SALT,
        iterations=_KDF_ITERATIONS, backend=default_backend(),
    ).derive(pw)
    if cache is not None:
        try:
            _write_cached_key(cache, _KEY_CACHE)
        except OSError:
            pass  # caching is best-effort; a write failure must not break capture
    return _KEY_CACHE


def _decrypt_value(enc: bytes, host_key: str, key: bytes) -> str | None:
    """Decrypt one `encrypted_value` blob. Returns None for a value we cannot
    decode (unknown scheme / bad padding) rather than raising, so a single odd
    cookie never sinks the whole extraction."""
    if enc[:3] != b"v10":
        # Unencrypted (rare) or a future scheme (v11/v20). We only understand v10.
        return None
    try:
        dec = Cipher(algorithms.AES(key), modes.CBC(_AES_IV),
                     backend=default_backend()).decryptor()
        pt = dec.update(enc[3:]) + dec.finalize()
        pad = pt[-1]
        if not 1 <= pad <= 16:
            return None
        pt = pt[:-pad]
        # Strip the SHA256(host) integrity prefix ONLY when it matches.
        if len(pt) >= 32 and pt[:32] == hashlib.sha256(host_key.encode()).digest():
            pt = pt[32:]
        return pt.decode("utf-8", errors="replace")
    except Exception:
        return None


def _copy_db(profile_dir: Path) -> tuple[Path, Path]:
    """Copy Cookies (+ WAL sidecars) into a private temp dir and return
    (temp_dir, cookies_copy). Copying the -wal/-shm files makes writes from a
    just-finished login visible without waiting for Chrome to checkpoint."""
    src = profile_dir / "Cookies"
    if not src.is_file():
        raise SessionAuthUnavailable(
            f"no Cookies DB at {src} — is the profile name right? "
            f"(default is 'Default'; check ~/Library/Application Support/Google/Chrome)")
    tmpdir = Path(tempfile.mkdtemp(prefix="asc-cookies-"))
    dst = tmpdir / "Cookies"
    shutil.copy2(src, dst)
    for sidecar in ("Cookies-wal", "Cookies-shm"):
        s = profile_dir / sidecar
        if s.is_file():
            shutil.copy2(s, tmpdir / sidecar)
    return tmpdir, dst


def _chrome_expires_to_unix(expires_utc: int) -> float | None:
    """Chrome expires_utc (µs since 1601) -> Unix seconds. 0 == session cookie
    (no persistent expiry), returned as None."""
    if not expires_utc:
        return None
    return expires_utc / 1_000_000 - _CHROME_EPOCH_OFFSET


def read_apple_cookies(profile: str = "Default", *,
                       key_cache: str | Path | None = _DEFAULT_KEY_CACHE) -> list[dict]:
    """Decrypt every apple.com-family cookie from the given Chrome profile.

    Returns storageState-style records: name/value/domain/path/expires/httpOnly/
    secure, where `expires` is Unix seconds or -1 for a session cookie (matching
    the Playwright convention capture_session.py writes).

    `key_cache` is the file the derived Keychain key is cached in (pass None to
    disable caching and always go to the Keychain).
    """
    _require_macos()
    import sqlite3

    key = _keychain_key(key_cache)
    tmpdir, dbpath = _copy_db(_chrome_profile_dir(profile))
    try:
        con = sqlite3.connect(f"file:{dbpath}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT host_key, name, encrypted_value, path, expires_utc, "
                "is_httponly, is_secure FROM cookies "
                "WHERE host_key LIKE '%apple.com'"
            ).fetchall()
        finally:
            con.close()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    out: list[dict] = []
    for host, name, enc, path, expires_utc, httponly, secure in rows:
        if not _is_apple_domain(host):   # SQL LIKE over-matches e.g. notapple.com
            continue
        value = _decrypt_value(enc, host, key)
        if value is None:
            continue
        unix = _chrome_expires_to_unix(expires_utc)
        out.append({
            "name": name,
            "value": value,
            "domain": host,
            "path": path or "/",
            "expires": -1 if unix is None else unix,
            "httpOnly": bool(httponly),
            "secure": bool(secure),
        })
    return out


def _itctx_expiry(cookies: list[dict]) -> float | None:
    """The real ASC session deadline, from the itctx cookie's embedded `ex`.

    itctx's value is `<base64url-json>|<token>|<token>`; the JSON carries
    `{"ex": "YYYY-M-D H:M:S"}`. Verified against this account's dqsid issue time:
    `ex` is UTC and equals issue + 8h, so we parse it as UTC (calendar.timegm).
    This is a truer expiry than myacinfo, which is a long-lived/session cookie and
    stays present long after the ASC session behind it has actually lapsed.

    Returns Unix seconds, or None if itctx is absent/unparseable.
    """
    import base64
    import calendar

    itctx = next((c for c in cookies if c["name"] == "itctx"), None)
    if itctx is None:
        return None
    try:
        head = itctx["value"].split("|", 1)[0]
        head += "=" * (-len(head) % 4)  # restore base64url padding
        ex = json.loads(base64.urlsafe_b64decode(head))["ex"]
        return calendar.timegm(time.strptime(ex, "%Y-%m-%d %H:%M:%S"))
    except (ValueError, KeyError, TypeError):
        return None


def session_status(cookies: list[dict], *, skew: float = 60.0) -> tuple[bool, str]:
    """Is there a usable ASC session in `cookies`? Returns (ok, human_reason).

    Valid == the myacinfo auth cookie is present AND, when itctx is present, its
    embedded 8-hour ASC session deadline has not passed (with a small skew so a
    session about to lapse is treated as already gone). itctx is the authoritative
    signal; myacinfo alone can linger after the ASC session behind it has expired.
    """
    auth = next((c for c in cookies if c["name"] == _AUTH_COOKIE), None)
    if auth is None:
        return False, f"{_AUTH_COOKIE} not present — not logged in to App Store Connect"

    now = time.time()
    n = len(cookies)

    # itctx: the real ASC session deadline, when we can read it.
    itctx_exp = _itctx_expiry(cookies)
    if itctx_exp is not None:
        when = time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(itctx_exp))
        if itctx_exp <= now + skew:
            return False, f"ASC session (itctx) expired at {when} — re-login required"
        mins = (itctx_exp - now) / 60
        left = f"{mins/60:.1f}h" if mins >= 90 else f"{mins:.0f}m"
        return True, f"valid session ({n} apple.com cookies; itctx expires {when}, ~{left} left)"

    # No itctx — fall back to the myacinfo cookie's own expiry.
    exp = auth["expires"]
    if exp != -1 and exp <= now + skew:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(exp))
        return False, f"{_AUTH_COOKIE} expired at {when} — re-login required"
    if exp == -1:
        return True, f"session cookie present ({n} apple.com cookies; no itctx to date)"
    days = (exp - now) / 86400
    return True, f"valid session ({n} apple.com cookies; {_AUTH_COOKIE} good for ~{days:.0f} more days)"


def read_best_apple_session(*, key_cache: str | Path | None = _DEFAULT_KEY_CACHE
                            ) -> tuple[str, list[dict], bool, str]:
    """Scan every Chrome profile and return the best ASC session as
    (profile, cookies, ok, reason).

    'Best' = a valid session with the latest itctx deadline; when none is valid,
    the profile whose session is closest to usable (newest itctx, else most
    apple.com cookies) so `reason` names the real blocker instead of a generic
    miss. This is what lets a session that is already open under 'Profile 1' (or
    any non-Default profile) be found without launching a new browser. Raises
    SessionAuthUnavailable only when NO profile holds any apple.com cookie.
    """
    best = None  # (rank, profile, cookies, ok, reason)
    for prof in _profiles_with_cookies():
        try:
            cookies = read_apple_cookies(prof, key_cache=key_cache)
        except SessionAuthUnavailable:
            continue  # unreadable profile (no Cookies DB / decrypt issue) — skip
        if not cookies:
            continue
        ok, reason = session_status(cookies)
        rank = (1 if ok else 0, _itctx_expiry(cookies) or 0.0, len(cookies))
        if best is None or rank > best[0]:
            best = (rank, prof, cookies, ok, reason)
    if best is None:
        raise SessionAuthUnavailable(
            f"no apple.com cookies in any Chrome profile — open {_ASC_LOGIN_URL} "
            f"in Chrome and sign in")
    _, prof, cookies, ok, reason = best
    return prof, cookies, ok, reason


def _try_read_session(profile: str | None, key_cache: str | Path | None
                      ) -> tuple[list[dict], bool, str]:
    """(cookies, ok, reason) for a specific profile, or the best across all when
    `profile` is None. Never raises — a total miss comes back as (,[] False,
    reason) so callers poll/prompt on it uniformly."""
    try:
        if profile is None:
            _, cookies, ok, reason = read_best_apple_session(key_cache=key_cache)
            return cookies, ok, reason
        cookies = read_apple_cookies(profile, key_cache=key_cache)
        ok, reason = session_status(cookies)
        return cookies, ok, reason
    except SessionAuthUnavailable as e:
        return [], False, str(e)


def _to_storage_state(cookies: list[dict]) -> dict:
    return {"cookies": cookies}


def _atomic_write(path: Path, state: dict) -> None:
    """Write state to path via tmp+replace so an in-place update can never leave
    a truncated/corrupt file — the old session survives any mid-write failure."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".asc-session-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _prompt_login_and_wait(profile: str | None, *, timeout: float, interval: float,
                           key_cache: str | Path | None) -> list[dict]:
    """Ask the human to log in to ASC in their normal Chrome, then poll the
    on-disk store until a VALID session appears (present and unexpired) or we time
    out. Polling on validity — not mere presence — means a stale/expired myacinfo
    left on disk does not count as success after a required re-login. `profile`
    None scans every profile, so it finds the login wherever the human does it."""
    print("\n  No valid App Store Connect session found in Chrome.")
    print(f"  1. In your Chrome, open:  {_ASC_LOGIN_URL}")
    print("  2. Sign in and finish 2FA.")
    print("  3. Leave the tab open — this will pick up the session automatically.\n")
    deadline = time.monotonic() + timeout
    while True:
        cookies, ok, reason = _try_read_session(profile, key_cache)
        if ok:
            print(f"  Detected: {reason}")
            return cookies
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SessionAuthUnavailable(
                f"timed out after {timeout:.0f}s waiting for App Store Connect "
                f"login ({reason})")
        print(f"  waiting for login… ({reason}) [{remaining:.0f}s left]")
        time.sleep(interval)


def capture(
    out_path: str | Path = _DEFAULT_STATE_PATH,
    *,
    profile: str | None = None,
    login_timeout: float = 300.0,
    poll_interval: float = 3.0,
    prompt_if_missing: bool = True,
    key_cache: str | Path | None = _DEFAULT_KEY_CACHE,
) -> int:
    """Ensure `out_path` holds a fresh ASC session read from Chrome. Returns the
    number of cookies stored.

    `profile` None (the default) scans every Chrome profile and takes the freshest
    valid session — so a session already open under any profile is picked up
    without launching a browser; pass a name to pin one profile. Reads Chrome now;
    if the session is valid it is written. If it is missing or expired and
    prompt_if_missing is set, the user is asked to log in and the store is polled
    until the session goes valid, then written. On failure the existing session
    file (if any) is left exactly as it was.
    """
    _require_macos()
    cookies, ok, reason = _try_read_session(profile, key_cache)
    if not ok:
        if not prompt_if_missing:
            raise SessionAuthUnavailable(reason)
        cookies = _prompt_login_and_wait(profile, timeout=login_timeout,
                                         interval=poll_interval, key_cache=key_cache)

    state = _to_storage_state(cookies)
    path = Path(out_path)
    _atomic_write(path, state)

    # Verify what we just wrote actually parses back to a valid session — belt and
    # suspenders so "success" is never reported over a bad file.
    written = json.loads(path.read_text()).get("cookies", [])
    ok, reason = session_status(written)
    if not ok:
        raise SessionAuthUnavailable(f"post-write check failed: {reason}")
    return len(written)


def recover(out_path: str | Path, *, settle_timeout: float = 40.0,
            settle_interval: float = 3.0) -> bool:
    """Best-effort, non-interactive refresh of `out_path` from the user's own,
    already-open Chrome. True iff a valid session was found and written; False
    (never raises) when Chrome has no usable session either — e.g. genuinely
    not logged in, this box isn't macOS, or Chrome isn't installed — so a
    caller can fall through to its own clear error instead of a stack trace.

    Flush-lag handling — why this polls instead of reading once: itctx/myacinfo
    are SESSION cookies (Chrome keeps them in memory and writes them to the
    on-disk store on a batched ~30s commit timer, not instantly). So in the short
    window right after the old session dies and the human re-logs-in, Chrome has a
    fresh session in memory that has NOT yet hit disk. A single read there would
    miss it and wrongly report "log in again". This does a fast read first (valid
    session already on disk → return immediately, no delay); only when a session
    is PRESENT but stale — exactly the just-re-logged-in-but-not-flushed state —
    does it briefly poll (up to `settle_timeout`) for the refreshed cookie to
    land. When NO session exists at all (genuinely logged out) it returns at once,
    so a real logout never costs the caller the settle wait. Pass settle_timeout=0
    to force the old read-once behavior.

    This is the single entry point orchestrator.py and push_session.py both
    call for "try the real Chrome before asking the human to do anything" —
    kept in one place so the two callers can never drift into different
    behavior for the same recovery step.
    """
    if not out_path:
        return False  # SessionAuth with no configured path — nowhere to write
    try:
        capture(out_path, prompt_if_missing=False)
        return True                       # valid session already flushed to disk
    except SessionAuthUnavailable:
        pass
    if settle_timeout <= 0:
        return False
    # Only wait if a session is present-but-stale (old cookie just died / login in
    # progress). No auth cookie at all == logged out → don't burn the settle time.
    cookies, ok, _ = _try_read_session(None, _DEFAULT_KEY_CACHE)
    if not any(c["name"] == _AUTH_COOKIE for c in cookies):
        return False
    deadline = time.monotonic() + settle_timeout
    while time.monotonic() < deadline:
        time.sleep(settle_interval)
        try:
            capture(out_path, prompt_if_missing=False)
            return True                   # refreshed session flushed to disk
        except SessionAuthUnavailable:
            continue
    return False


def _main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(
        description="Extract the App Store Connect session from your open Chrome (macOS).")
    ap.add_argument("-o", "--out", default=os.environ.get("APPLE_SESSION_STATE_PATH", _DEFAULT_STATE_PATH),
                    help=f"storageState output path (default: {_DEFAULT_STATE_PATH} or $APPLE_SESSION_STATE_PATH)")
    ap.add_argument("-p", "--profile", default=None,
                    help="Chrome profile directory name; omit to scan every profile "
                         "and take the freshest valid session (default: scan all)")
    ap.add_argument("--timeout", type=float, default=300.0,
                    help="seconds to wait for an interactive login (default: 300)")
    ap.add_argument("--poll-interval", type=float, default=3.0,
                    help="seconds between login-poll checks (default: 3)")
    ap.add_argument("--check", action="store_true",
                    help="only report session status; do not prompt or write")
    ap.add_argument("--no-prompt", action="store_true",
                    help="fail instead of prompting when no valid session exists")
    ap.add_argument("--key-file", default=_DEFAULT_KEY_CACHE,
                    help=f"cache file for the derived Chrome key (default: {_DEFAULT_KEY_CACHE})")
    ap.add_argument("--no-cache-key", action="store_true",
                    help="do not cache the Chrome key; hit the Keychain (and prompt) every run")
    ap.add_argument("--cache-key", action="store_true",
                    help="approve the Keychain prompt ONCE, store the derived Chrome key, "
                         "and exit — every later run reads the cache instead of prompting")
    args = ap.parse_args(argv)

    key_cache = None if args.no_cache_key else args.key_file
    try:
        if args.cache_key:
            # One deliberate prompt, on the user's terms, instead of one that
            # ambushes them mid-deploy. A cache hit here means zero prompts.
            reset_key_cache()
            _keychain_key(args.key_file)
            print(f"Chrome key cached at {args.key_file}\n"
                  f"No further Keychain prompts until that file is deleted.")
            return 0
        if args.check:
            cookies, ok, reason = _try_read_session(args.profile, key_cache)
            print(("OK: " if ok else "STALE: ") + reason)
            return 0 if ok else 1
        n = capture(args.out, profile=args.profile, login_timeout=args.timeout,
                    poll_interval=args.poll_interval, prompt_if_missing=not args.no_prompt,
                    key_cache=key_cache)
        print(f"Wrote {n} apple.com cookies to {args.out}")
        return 0
    except SessionAuthUnavailable as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(_main())