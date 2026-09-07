"""Central configuration, loaded from environment / .env.

No secret is hardcoded. `load_config()` reads the .env FILE (python-dotenv's
`dotenv_values`, which returns a plain mapping and mutates nothing), falls back
to the process environment for anything the file does not set, and validates
with a Pydantic v2 model. Secrets are held in pydantic SecretStr and redacted by
`redacted()` for safe logging.

Nothing here writes to os.environ, and that is the load-bearing part.
`load_dotenv()` both mutates the process environment AND refuses to override an
already-set variable, so a long-lived process (the dashboard) that called this
once pinned the first values it ever read and kept serving them after the file
changed — saves appeared not to take, and runs used config nobody could see any
more. Three separate call sites had grown their own override workarounds for
that. Reading the file into a local mapping each time removes the cause, and the
workarounds are gone.

Precedence stays conventional — a real environment variable overrides the file —
because that is how a caller deliberately forces a setting on a child process
(the dashboard spawns runs with APPLE_SESSION_CAPTURE=0 so a headless deploy can
never open a Chrome window nobody can see). Inverting it would let a .env key
silently defeat that. With the pollution gone, os.environ only ever holds what
someone actually exported, so this ordering is now safe as well as standard.

Grouped by the subsystem that consumes each value:
  ASC_*      -> auth/jwt_token.py (ES256 JWT) and deploy/asc_client.py
  NVIDIA_*   -> llm/pool.py + llm/nvidia_client.py — every agent
  LLM_*      -> settings both clients share (timeout, retries, repair attempts)
  JOB_*      -> deploy/jobs.py (durable store)
  DEPLOY_*   -> deploy/state_machine.py
  POLL_*     -> the appVersionState poller
  APPLE_*    -> phase-3 session auth (Iris) — used later
"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, SecretStr, field_validator

try:
    from dotenv import dotenv_values
except ImportError:  # pragma: no cover
    dotenv_values = None


class Config(BaseModel):
    # --- App Store Connect JWT (auth/jwt_token.py) ---
    asc_key_id: str                        # header kid; from the .p8 filename (AuthKey_<KEYID>.p8)
    asc_issuer_id: SecretStr               # payload iss; ASC > Users and Access > Integrations > Keys
    asc_p8_path: str                       # path to the AuthKey_*.p8 private key
    asc_token_duration: int = 500          # seconds; DEFAULT 500, Apple MAX 1200
    asc_base_url: str = "https://api.appstoreconnect.apple.com"
    # Apple-side pacing. Locale pushes fan out per locale, so cap in-flight requests
    # (deliver uses 10) and retry 429/5xx in place rather than spending a deploy
    # phase attempt on a transient reply.
    asc_max_concurrency: int = 10
    asc_max_retries: int = 5
    asc_backoff_cap_seconds: float = 60.0   # ceiling for the doubling 429 backoff
    asc_server_error_delay: float = 3.0     # pause before retrying a 500/502/503/504

    # --- NVIDIA NIM: every agent (llm/pool.py) ---
    # OpenAI-compatible chat completions. One provider, one model, one key pool:
    # the agents write from the input they are given, so nothing here needs a
    # search product, and the model IS named and the temperature IS ours.
    nvidia_api_key: SecretStr = SecretStr("")  # one key, shared by Agent-2 and Agent-3
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"      # default; NVIDIA's hosted NIM endpoint
    # Required from .env, never defaulted: a default here silently substitutes a
    # different model than the operator configured, which is how every logged run
    # stayed on an old model after the .env had been switched.
    nvidia_model: str = ""
    nvidia_rpm: int = 40
    nvidia_max_inflight: int | None = None
    nvidia_cooldown_seconds: float = 5.0
    nvidia_max_wait_seconds: float = 120.0
    nvidia_breaker_threshold: int = 5
    # Per-agent sampling on the NVIDIA side. Privacy is a legal declaration mapped
    # to a fixed enum list, so it is sampled at 0; content is prose.
    llm_temperature_content: float = 0.7       # Agent-1 Content
    llm_temperature_privacy: float = 0.0       # Agent-3 Privacy

    llm_request_timeout: float = 0.0
    llm_max_tokens: int | None = None
    # Backoff before retrying a transport error (ReadTimeout, ConnectError) —
    # doubles each attempt, capped, so identical retries aren't fired back-to-back.
    llm_retry_backoff_seconds: float = 2.0
    llm_retry_backoff_cap_seconds: float = 30.0

    # --- Manufacture behavior (manufacture/graph.py) ---
    llm_max_attempts: int = 3              # per-field repair-loop cap before halt-to-human

    # --- Deploy durable store + runner ---
    job_db_path: str = "asc_jobs.db"       # sqlite path, or a Postgres DSN in production
    deploy_max_attempts_per_phase: int = 3

    # --- appVersionState poller ---
    poll_interval_seconds: int = 30
    poll_timeout_seconds: int = 3600

    # App Review contact phone (international format, e.g. +91...). The same person
    # is the review contact for every app, so it lives here once instead of in each
    # input; an input's own review.contact_phone still wins when it sets one.
    apple_review_contact_phone: str = ""

    # --- Phase-3 session auth (Iris) — used later ---
    apple_id: str | None = None
    apple_session_state_path: str | None = None
    # Dedicated Chrome profile for CDP session capture. Must NOT be the user's
    # default profile: Chrome 136+ ignores --remote-debugging-port there.
    apple_debug_profile_dir: str = "secrets/asc-chrome-profile"
    apple_debug_port: int = 9222
    # Seconds to wait for the human to finish login+2FA in the capture window.
    apple_login_timeout_seconds: float = 300.0
    # Seconds to wait for the trusted dedicated profile to silently re-mint a
    # session (no human, no 2FA) before concluding Apple's ~30-day device trust
    # has lapsed and an interactive login is required. A trusted profile refreshes
    # in a few seconds; this is only the give-up bound.
    apple_trust_refresh_timeout_seconds: float = 60.0
    # Set false (APPLE_SESSION_CAPTURE=0) to skip auto-launch and only accept a
    # pasted Cookie header — e.g. on a headless box with no display.
    apple_session_capture: bool = True

    log_level: str = "INFO"

    @field_validator("asc_token_duration")
    @classmethod
    def _duration_within_apple_max(cls, v: int) -> int:
        if not (1 <= v <= 1200):
            raise ValueError("asc_token_duration must be 1..1200 (Apple max is 1200s)")
        return v

    def nvidia_key_plain(self) -> str:
        return self.nvidia_api_key.get_secret_value()


    def validate_runtime(self) -> None:
        """Checks that only make sense at run time (file must exist, etc.)."""
        if not Path(self.asc_p8_path).is_file():
            raise FileNotFoundError(f"ASC_P8_PATH does not exist: {self.asc_p8_path}")

    @staticmethod
    def _fingerprint(key: str) -> str:
        """Enough of a key to tell WHICH credential is loaded, never enough to use
        it. The vendor prefix is the part that actually distinguishes them."""
        return f"{key[:8]}...{key[-4:]}" if key else "(none)"


    def nvidia_key_fingerprint(self) -> str:
        return self._fingerprint(self.nvidia_key_plain())

    def config_warnings(self) -> list[str]:
        """Configuration that loads but cannot run, named exactly and with the fix.

        Not raised, because each one is loadable — surfaced instead by every place
        that shows config (the CLI banner at startup, the dashboard's /api/config)
        so one definition serves both rather than each growing its own copy.
        Every message must name the offending value and the box to change: this
        text is the whole of what an operator gets before a run 401s minutes in.
        """
        out = []
        nv = self.nvidia_key_plain()
        if not nv:
            out.append(
                "NVIDIA_API_KEY is empty. Agent-2 (content) and Agent-3 (privacy) run on "
                "NVIDIA, so a run halts at manufacture without it.")
        elif is_url(nv):
            out.append(
                "NVIDIA_API_KEY holds a URL, not a key — the endpoint belongs in "
                "NVIDIA_BASE_URL. Paste the nvapi- key into 'Agent-2/3 API key'.")
        elif not nv.startswith("nvapi-"):
            out.append(
                f"NVIDIA_API_KEY is not an NVIDIA key (starts {nv[:6]!r}) — NVIDIA answers "
                f"it with 401. Paste a key that starts 'nvapi-' into 'Agent-2/3 key' below.")
        bad_nv_url = endpoint_problem(self.nvidia_base_url, "NVIDIA_BASE_URL",
                                      NVIDIA_DEFAULT_URL)
        if bad_nv_url:
            out.append(bad_nv_url)
        if not self.nvidia_model:
            out.append(
                "NVIDIA_MODEL is empty. It is the whole model choice for Agent-2 and "
                "Agent-3, and the endpoint rejects a request without it.")
        return out

    def redacted(self) -> dict:
        d = self.model_dump()
        d["asc_issuer_id"] = "***"
        d["nvidia_api_key"] = "***"
        return d


# An API key pasted into an endpoint box is the mistake this guards: the value
# then reaches a log line, a dashboard page and an exception message, all of
# which are places a key must never appear.
_KEY_PREFIXES = ("nvapi-", "pplx-", "sk-", "Bearer ")


def looks_like_key(value: str) -> bool:
    return (value or "").strip().startswith(_KEY_PREFIXES)


def redact_key_like(value: str) -> str:
    """A config value safe to print. A key-shaped value comes back fingerprinted,
    never whole — this is called on every endpoint before it is logged or served,
    because an endpoint field is exactly where a mistyped key ends up."""
    v = (value or "").strip()
    if not v:
        return "(unset)"
    if looks_like_key(v):
        return f"{v[:8]}...{v[-4:]}"          # fingerprint only, never the key
    return v


def is_url(value: str) -> bool:
    return (value or "").strip().lower().startswith(("http://", "https://"))


def endpoint_problem(url: str, env_key: str, default: str) -> str | None:
    """The one-line reason `url` cannot be an endpoint, or None. Shared by the
    startup banner, the dashboard and the client builders so all three name the
    same .env line and the same fix."""
    if is_url(url):
        return None
    fix = (f"Set {env_key} to {default}, or delete the line to use that default.")
    if looks_like_key(url):
        key_env = env_key.replace("_BASE_URL", "_API_KEY")
        return (f"{env_key} holds an API key ({redact_key_like(url)}), not a URL — "
                f"that value belongs in {key_env}. {fix}")
    return f"{env_key} is not a URL ({redact_key_like(url)}) — it needs an http:// or https:// scheme. {fix}"


NVIDIA_DEFAULT_URL = "https://integrate.api.nvidia.com/v1"


def _key(raw: str | None) -> str:
    # Tolerate a key pasted with surrounding quotes.
    return (raw or "").strip().strip('"').strip("'")


# THE config directory, defined once. __main__ and the dashboard import this
# rather than recomputing it; three independent copies of `Path.home() /
# ".asc-pipeline"` is how the dashboard ended up reading a different .env, a
# different runs/ and a different output/ than the pipeline wrote to.
APP_HOME = Path.home() / ".asc-pipeline"

OUTPUT_DIR = Path(__file__).resolve().parents[1] / "output"

# The endpoint and the preset are the whole model decision, so both are required
# and neither is defaulted: it must live in .env and nowhere else, and a missing
# entry has to fail loudly here rather than quietly resolve to a preset nobody chose.
# NVIDIA_MODEL is the whole model decision and is never defaulted — a default
# here silently substitutes a different model than the operator configured. The
# endpoint is NOT here: there is one URL that accepts this request shape, so it
# defaults in code and a .env line only has to exist to point somewhere else. The
# API key is not here either: an input-only command (validate-input,
# import-console) never calls a model, so a missing key fails in
# build_nvidia_client instead.
_REQUIRED_KEYS = ("ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_P8_PATH", "NVIDIA_MODEL")


def load_config(env_path: str | os.PathLike = APP_HOME / ".env") -> Config:
    env_path = Path(env_path)
    env_file_found = env_path.is_file()
    file_values = {}
    if dotenv_values is not None and env_file_found:
        file_values = {k: v for k, v in dotenv_values(env_path).items() if v is not None}
    e = {**file_values, **os.environ}
    missing = [k for k in _REQUIRED_KEYS if not e.get(k)]
    if missing:
        raise RuntimeError(
            f"missing required env var(s) {', '.join(missing)}. "
            f"Checked .env at {env_path} (found: {env_file_found}, "
            f"dotenv installed: {dotenv_values is not None}). "
            "Either the file isn't at that path on this machine, python-dotenv "
            "isn't installed in this interpreter, or the key isn't actually set in it."
            + (" PERPLEXITY_* keys are no longer read at all: every agent runs on the "
               "NVIDIA model now. Set NVIDIA_API_KEY and NVIDIA_MODEL."
               if any(k.startswith("PERPLEXITY_") for k in e) else "")
        )
    return Config(
        asc_key_id=e["ASC_KEY_ID"],
        asc_issuer_id=e["ASC_ISSUER_ID"],
        asc_p8_path=e["ASC_P8_PATH"],
        asc_token_duration=int(e.get("ASC_TOKEN_DURATION", 500)),
        asc_base_url=e.get("ASC_BASE_URL", "https://api.appstoreconnect.apple.com"),
        asc_max_concurrency=int(e.get("ASC_MAX_CONCURRENCY", 10)),
        asc_max_retries=int(e.get("ASC_MAX_RETRIES", 5)),
        asc_backoff_cap_seconds=float(e.get("ASC_BACKOFF_CAP_SECONDS", 60.0)),
        asc_server_error_delay=float(e.get("ASC_SERVER_ERROR_DELAY", 3.0)),
        nvidia_api_key=_key(e.get("NVIDIA_API_KEY")),
        nvidia_base_url=e.get("NVIDIA_BASE_URL",
                              "https://integrate.api.nvidia.com/v1").strip(),
        # Indexed, not .get(): _REQUIRED_KEYS has proved it is set, and a fallback
        # here would reintroduce the silent model substitution.
        nvidia_model=e["NVIDIA_MODEL"].strip(),
        nvidia_rpm=int(e.get("NVIDIA_RPM", 40)),
        nvidia_max_inflight=int(e["NVIDIA_MAX_INFLIGHT"]) if e.get("NVIDIA_MAX_INFLIGHT") else None,
        nvidia_cooldown_seconds=float(e.get("NVIDIA_COOLDOWN_SECONDS", 5.0)),
        nvidia_max_wait_seconds=float(e.get("NVIDIA_MAX_WAIT_SECONDS", 120.0)),
        nvidia_breaker_threshold=int(e.get("NVIDIA_BREAKER_THRESHOLD", 5)),
        llm_temperature_content=float(e.get("LLM_TEMPERATURE_CONTENT", 0.7)),
        llm_temperature_privacy=float(e.get("LLM_TEMPERATURE_PRIVACY", 0.0)),
        llm_request_timeout=float(e.get("LLM_REQUEST_TIMEOUT", 0.0)),
        llm_max_tokens=int(e["LLM_MAX_TOKENS"]) if e.get("LLM_MAX_TOKENS") else None,
        llm_retry_backoff_seconds=float(e.get("LLM_RETRY_BACKOFF_SECONDS", 2.0)),
        llm_retry_backoff_cap_seconds=float(e.get("LLM_RETRY_BACKOFF_CAP_SECONDS", 30.0)),
        llm_max_attempts=int(e.get("LLM_MAX_ATTEMPTS", 3)),
        job_db_path=e.get("JOB_DB_PATH", "asc_jobs.db"),
        deploy_max_attempts_per_phase=int(e.get("DEPLOY_MAX_ATTEMPTS_PER_PHASE", 3)),
        poll_interval_seconds=int(e.get("POLL_INTERVAL_SECONDS", 30)),
        poll_timeout_seconds=int(e.get("POLL_TIMEOUT_SECONDS", 3600)),
        apple_review_contact_phone=e.get("APPLE_REVIEW_CONTACT_PHONE", ""),
        apple_id=e.get("APPLE_ID"),
        apple_session_state_path=e.get("APPLE_SESSION_STATE_PATH"),
        apple_debug_profile_dir=e.get("APPLE_DEBUG_PROFILE_DIR", "secrets/asc-chrome-profile"),
        apple_debug_port=int(e.get("APPLE_DEBUG_PORT", 9222)),
        apple_login_timeout_seconds=float(e.get("APPLE_LOGIN_TIMEOUT_SECONDS", 300.0)),
        apple_trust_refresh_timeout_seconds=float(e.get("APPLE_TRUST_REFRESH_TIMEOUT_SECONDS", 60.0)),
        apple_session_capture=e.get("APPLE_SESSION_CAPTURE", "1") not in ("0", "false", "False"),
        log_level=e.get("LOG_LEVEL", "INFO"),
    )
