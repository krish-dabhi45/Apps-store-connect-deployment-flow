"""Central configuration, loaded from environment / .env.

No secret is hardcoded. `load_config()` reads .env (python-dotenv) then the
process environment, and validates with a Pydantic v2 model. Secrets are held
in pydantic SecretStr and redacted by `redacted()` for safe logging.

Grouped by the subsystem that consumes each value:
  ASC_*      -> auth/jwt_token.py (ES256 JWT) and deploy/asc_client.py
  NVIDIA_*   -> llm/pool.py and the concrete LLM client
  LLM_*      -> manufacture/graph.py (repair attempts, agent temperatures)
  ASO_*      -> generation/aso_keywords.py (Agent-4 keyword harvest budget)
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
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None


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

    # --- NVIDIA NIM key pool (llm/pool.py) ---
    nvidia_api_keys: list[SecretStr]       # 1..N keys; each key = 40 RPM ceiling
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"
    nvidia_model: str = "meta/llama-3.1-70b-instruct"  # must support guided_json/structured output
    nvidia_rpm: int = 40
    nvidia_max_inflight: int | None = None
    nvidia_cooldown_seconds: float = 5.0
    nvidia_max_wait_seconds: float = 120.0
    nvidia_breaker_threshold: int = 5
    # Per-request read timeout (seconds). Reasoning models (e.g. step-3.7) emit
    # thinking tokens before the answer, so a completion can take far longer than a
    # normal instruct model. This is the per-chunk read timeout on the streamed
    # response; 0 (the default) means "no read timeout — wait as long as the model
    # needs". Set a positive number of seconds only if you want to bound the wait.
    llm_request_timeout: float = 0.0
    # Cap on generated tokens per completion. None = provider default, which for
    # a reasoning model's thinking budget can be large enough to blow past
    # llm_request_timeout on nearly every call. Set once you know how many
    # tokens your actual field JSON needs.
    llm_max_tokens: int | None = None
    # Backoff before retrying a transport error (ReadTimeout, ConnectError) —
    # doubles each attempt, capped, so identical retries aren't fired back-to-back.
    llm_retry_backoff_seconds: float = 2.0
    llm_retry_backoff_cap_seconds: float = 30.0

    # --- Manufacture behavior (manufacture/graph.py) ---
    llm_max_attempts: int = 3              # per-field repair-loop cap before halt-to-human
    llm_temperature_content: float = 0.7   # Agent-1 content generator
    llm_temperature_privacy: float = 0.0   # Agent-2 privacy mapper (LLM, temp 0 for stable token mapping)
    llm_temperature_aso: float = 0.4       # Agent-4a ASO writer (packing verified terms, not inventing copy)
    # Agent-4a copies one entry from a pre-ranked shortlist and writes ~30 characters
    # of subtitle. That is selection, not reasoning, and a reasoning model bills its
    # full chain of thought for it — 843s on stepfun-ai/step-3.7-flash in a live run,
    # longer than Agent-1 spent writing the whole 4000-char description. Point this at
    # a fast instruct model and Agent-1 keeps the reasoning model for prose. Empty =
    # use NVIDIA_MODEL for both.
    aso_writer_model: str = ""

    # --- ASO_* : Agent-4 keyword harvest (generation/aso_keywords.py) ---------
    # Every value here is a latency knob. Raising cap/anchors buys keyword recall
    # and costs wall clock on manufacture's critical path; aso_timeout_seconds is
    # the hard ceiling that cost can ever reach before the run falls back to
    # Agent-1's own keywords.
    aso_enabled: bool = True
    aso_concurrency: int = 8               # simultaneous iTunes requests; >12 starts drawing 403s
    aso_timeout_seconds: float = 45.0      # hard deadline for the whole harvest, then fall back
    # Measured live on the same description: cap 24 -> 15 keywords in 5.3s, cap 48 ->
    # 23 keywords in 6.3s. The extra second buys the terms that actually fill the
    # 100-byte field — `blocker` (popularity 64, difficulty 6,078, EASY) and
    # `incognito` (57) were both invisible at 24. An E2E run at 24 shipped a 40-byte
    # keyword field because the harvest had no vocabulary left after the name and
    # subtitle took their share.
    aso_cap: int = 48                      # candidates put through reverse-SERP verification
    aso_apps_per_seed: int = 12            # competitors pulled per seed (vocabulary breadth)
    aso_anchors: int = 3                   # seeds alphabet-expanded for demand-side long-tail
    aso_subtitle_apps: int = 10            # competitor product pages fetched for their subtitles
    # OFF by default: the seed call is one full generation on manufacture's critical
    # path (164s and 594s measured on stepfun-ai/step-3.7-flash), against ~1-2s for
    # the heuristic seeder — which is autocomplete-validated against Apple, so word
    # sense is settled by the store, not by grammar. Its edge is messy human input
    # (typos, compounds); Agent-1's description is already clean prose.
    aso_seed_llm: bool = False
    aso_cache_dir: str = "output/aso/cache"
    aso_cache_ttl_hours: int = 168         # 7 days; a re-run inside the TTL does zero HTTP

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

    @field_validator("nvidia_api_keys")
    @classmethod
    def _at_least_one_key(cls, v: list[SecretStr]) -> list[SecretStr]:
        if not v:
            raise ValueError("at least one NVIDIA API key is required")
        return v

    def nvidia_keys_plain(self) -> list[str]:
        return [k.get_secret_value() for k in self.nvidia_api_keys]

    def validate_runtime(self) -> None:
        """Checks that only make sense at run time (file must exist, etc.)."""
        if not Path(self.asc_p8_path).is_file():
            raise FileNotFoundError(f"ASC_P8_PATH does not exist: {self.asc_p8_path}")

    def redacted(self) -> dict:
        d = self.model_dump()
        d["asc_issuer_id"] = "***"
        d["nvidia_api_keys"] = [f"***({len(self.nvidia_api_keys)} keys)"]
        return d


def _split_keys(raw: str | None) -> list[str]:
    # Tolerate users wrapping keys in quotes, e.g. "k1","k2" or 'k1', 'k2'.
    return [k.strip().strip('"').strip("'") for k in (raw or "").split(",") if k.strip().strip('"').strip("'")]


def _raw_env_value(env_path: str | os.PathLike, key: str) -> str | None:
    """Read a variable's raw value straight from the .env file. Used as a fallback
    because python-dotenv silently drops a quoted comma-list like KEY="a","b"."""
    try:
        for line in Path(env_path).read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and line.startswith(f"{key}="):
                return line.partition("=")[2]
    except OSError:
        return None
    return None


_APP_HOME = Path.home() / ".asc-pipeline"


_REQUIRED_KEYS = ("ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_P8_PATH")


def load_config(env_path: str | os.PathLike = _APP_HOME / ".env") -> Config:
    env_path = Path(env_path)
    env_file_found = env_path.is_file()
    if load_dotenv is not None and env_file_found:
        load_dotenv(env_path)
    e = os.environ
    missing = [k for k in _REQUIRED_KEYS if not e.get(k)]
    if missing:
        raise RuntimeError(
            f"missing required env var(s) {', '.join(missing)}. "
            f"Checked .env at {env_path} (found: {env_file_found}, "
            f"dotenv installed: {load_dotenv is not None}). "
            "Either the file isn't at that path on this machine, python-dotenv "
            "isn't installed in this interpreter, or the key isn't actually set in it."
        )
    # If dotenv dropped/mangled the keys (quoted comma-list), read them raw.
    nvidia_keys_raw = e.get("NVIDIA_API_KEYS")
    if not _split_keys(nvidia_keys_raw):
        nvidia_keys_raw = _raw_env_value(env_path, "NVIDIA_API_KEYS") or nvidia_keys_raw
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
        nvidia_api_keys=_split_keys(nvidia_keys_raw),
        nvidia_base_url=e.get("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1"),
        nvidia_model=e.get("NVIDIA_MODEL", "meta/llama-3.1-70b-instruct"),
        nvidia_rpm=int(e.get("NVIDIA_RPM", 40)),
        nvidia_max_inflight=int(e["NVIDIA_MAX_INFLIGHT"]) if e.get("NVIDIA_MAX_INFLIGHT") else None,
        nvidia_cooldown_seconds=float(e.get("NVIDIA_COOLDOWN_SECONDS", 5.0)),
        nvidia_max_wait_seconds=float(e.get("NVIDIA_MAX_WAIT_SECONDS", 120.0)),
        nvidia_breaker_threshold=int(e.get("NVIDIA_BREAKER_THRESHOLD", 5)),
        llm_request_timeout=float(e.get("LLM_REQUEST_TIMEOUT", 0.0)),
        llm_max_tokens=int(e["LLM_MAX_TOKENS"]) if e.get("LLM_MAX_TOKENS") else None,
        llm_retry_backoff_seconds=float(e.get("LLM_RETRY_BACKOFF_SECONDS", 2.0)),
        llm_retry_backoff_cap_seconds=float(e.get("LLM_RETRY_BACKOFF_CAP_SECONDS", 30.0)),
        llm_max_attempts=int(e.get("LLM_MAX_ATTEMPTS", 3)),
        llm_temperature_content=float(e.get("LLM_TEMPERATURE_CONTENT", 0.7)),
        llm_temperature_privacy=float(e.get("LLM_TEMPERATURE_PRIVACY", 0.0)),
        llm_temperature_aso=float(e.get("LLM_TEMPERATURE_ASO", 0.4)),
        aso_writer_model=e.get("ASO_WRITER_MODEL", ""),
        aso_enabled=e.get("ASO_ENABLED", "1") not in ("0", "false", "False"),
        aso_concurrency=int(e.get("ASO_CONCURRENCY", 8)),
        aso_timeout_seconds=float(e.get("ASO_TIMEOUT_SECONDS", 45.0)),
        aso_cap=int(e.get("ASO_CAP", 48)),
        aso_apps_per_seed=int(e.get("ASO_APPS_PER_SEED", 12)),
        aso_anchors=int(e.get("ASO_ANCHORS", 3)),
        aso_subtitle_apps=int(e.get("ASO_SUBTITLE_APPS", 10)),
        aso_seed_llm=e.get("ASO_SEED_LLM", "0") not in ("0", "false", "False"),
        aso_cache_dir=e.get("ASO_CACHE_DIR", "output/aso/cache"),
        aso_cache_ttl_hours=int(e.get("ASO_CACHE_TTL_HOURS", 168)),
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
