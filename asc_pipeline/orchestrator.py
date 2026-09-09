"""Pipeline orchestration as small, injectable async stages, so the whole flow
is testable offline with a fake LLM client and a mock Apple transport. `__main__`
is a thin CLI over these.

Flow:  input.json -> validate -> manufacture -> shape -> deploy phases
        -> (stop at manual submit gate) -> submit -> poll appVersionState
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from dataclasses import dataclass
from pathlib import Path

from .config import NVIDIA_DEFAULT_URL, Config, endpoint_problem
from .execution.app_provision import ensure_app
from .execution.asc_client import AscClient, review_details_blockers
from .execution.auth import chrome_session
from .execution.auth.jwt_token import JWTConfig, TokenProvider
from .execution.auth.session import SessionAuth, SessionAuthUnavailable
from .execution.iris_client import IrisClient
from .execution.jobs import PHASE_ORDER, Job, JobStore, Status
from .execution.phase_runner import Handler, Phase
from .execution.phase_runner import run as run_phases
from .execution.plan import _review_details, to_deploy_plan
from .execution.poller import wait_for_build_valid
from .generation.graph import LLMClient, run_manufacture
from .generation.llm.nvidia_client import NvidiaClient, NvidiaError
from .generation.llm.pool import KeyPool
from .halt import PipelineHalt
from .input_validator import to_concept
from .raw_input import PipelineInput

log = logging.getLogger(__name__)


# Used whenever APPLE_SESSION_STATE_PATH is unset in .env, so a session
# captured once is found by every caller that needs it — resolve_iris_for_run
# (app creation) and the PUSH_SESSION deploy phase (App Privacy) must resolve
# to the SAME path, or a real session on disk silently looks missing to one
# of them.
DEFAULT_SESSION_STATE_PATH = "secrets/asc_iris_session.json"


def session_state_path(cfg: Config) -> str:
    return cfg.apple_session_state_path or DEFAULT_SESSION_STATE_PATH


def build_nvidia_key_pool(cfg: Config) -> KeyPool:
    """The one key pool. It meters the per-minute rate, cools a 429'd key and
    opens the breaker for every agent, because every agent is on NVIDIA."""
    return KeyPool(
        [cfg.nvidia_key_plain()], rpm=cfg.nvidia_rpm, max_inflight=cfg.nvidia_max_inflight,
        cooldown_default=cfg.nvidia_cooldown_seconds, max_wait=cfg.nvidia_max_wait_seconds,
        breaker_threshold=cfg.nvidia_breaker_threshold,
    )


def build_nvidia_client(cfg: Config, pool: KeyPool | None = None) -> NvidiaClient:
    """Every agent. NVIDIA_MODEL is the model decision; the per-agent temperature
    is passed by the graph at call time.

    Raised, not warned, on a missing key: both agents are on manufacture's
    critical path, so a run without this key halts at the first call anyway —
    failing here names the .env key instead of surfacing as a 401 minutes in.
    """
    if not cfg.nvidia_key_plain():
        raise RuntimeError("NVIDIA_API_KEY is empty — every agent runs on NVIDIA. "
                           "Set it in ~/.asc-pipeline/.env.")
    bad = endpoint_problem(cfg.nvidia_base_url, "NVIDIA_BASE_URL", NVIDIA_DEFAULT_URL)
    if bad:
        raise RuntimeError(bad)
    return NvidiaClient(pool or build_nvidia_key_pool(cfg), cfg.nvidia_base_url,
                        cfg.nvidia_model,
                        temperature=cfg.llm_temperature_content,
                        request_timeout=cfg.llm_request_timeout,
                        max_tokens=cfg.llm_max_tokens,
                        retry_backoff_seconds=cfg.llm_retry_backoff_seconds,
                        retry_backoff_cap_seconds=cfg.llm_retry_backoff_cap_seconds)


async def close_llm(*clients) -> None:
    """Close each distinct client once, tolerating None. Every agent shares one
    client, and closing a shared httpx client while a sibling agent is still
    waiting on its response tears that request down."""
    seen = set()
    for c in clients:
        if c is not None and id(c) not in seen:
            seen.add(id(c))
            await c.aclose()


def build_asc_client(cfg: Config) -> AscClient:
    tp = TokenProvider(JWTConfig.from_p8_file(
        cfg.asc_key_id, cfg.asc_issuer_id.get_secret_value(), cfg.asc_p8_path,
        duration=cfg.asc_token_duration))
    return AscClient(tp, base_url=cfg.asc_base_url,
                     max_concurrency=cfg.asc_max_concurrency,
                     max_retries=cfg.asc_max_retries,
                     backoff_cap_seconds=cfg.asc_backoff_cap_seconds,
                     server_error_delay=cfg.asc_server_error_delay)


def session_freshness(session: SessionAuth) -> tuple[bool, str | None]:
    """Is the persisted session actually usable? (fresh, reason_if_not).

    cookie_header() only checks that apple.com cookies exist; it cannot tell a
    live session from one whose 8-hour ASC window has lapsed. We reuse
    chrome_session.session_status (the itctx-expiry check) so a stale file is
    rejected here instead of blowing up later as a 401 from iris.create_app.
    """
    try:
        path = session.ensure_authenticated()          # raises if no file
    except SessionAuthUnavailable as e:
        return False, str(e)
    try:
        cookies = json.loads(Path(path).read_text()).get("cookies", [])
    except (OSError, ValueError) as e:
        return False, f"unreadable session file: {e}"
    return chrome_session.session_status(cookies)


def build_iris_client(session: SessionAuth) -> IrisClient | None:
    """An Iris client bound to the persisted session's cookies, or None when no
    usable session exists — in which case a missing app halts for a human instead
    of being created. Reuses the same storageState as the privacy phase.

    Returns None for a stale/expired session too (not just a missing one), so the
    caller re-captures rather than sending doomed requests to Iris."""
    fresh, _ = session_freshness(session)
    if not fresh:
        return None
    try:
        return IrisClient(session.cookie_header())
    except SessionAuthUnavailable:
        return None


async def resolve_iris_for_run(cfg: Config, asc: AscClient, pi: PipelineInput) -> IrisClient | None:
    """The in-flow Iris session step, run as part of an E2E deploy — never a
    separate command.

    An existing app whose input has skip_session:true is reused with no session —
    nothing downstream will touch Iris, so there is nothing to capture for.
    Otherwise (a new app, or an existing app whose PUSH_SESSION phase will run)
    a live session is resolved in this order:

      1. a still-valid session already saved on disk → use it;
      2. else read directly from the user's own, already-open Chrome (no new
         browser window, no interactive wait — works immediately whenever
         they're already logged in to appstoreconnect.apple.com);
      3. else refresh silently from the dedicated Chrome profile's ~30-day Apple
         device trust (no human, no 2FA) — the fallback once (2) can't find
         anything, e.g. non-macOS or Chrome not installed;
      4. else (never logged in, or trust lapsed after ~30 days) open the dedicated
         profile for ONE interactive 2FA login that re-establishes the trust;
      5. else paste a Cookie header (headless box / non-macOS / capture disabled).

    So the human signs in about once a month, not every ~8 hours. Returns the
    client, or None (a valid session on disk is handled by the caller; a
    declined/failed capture returns None so ensure_app halts with a clear message).
    """
    # One path for both read and write, so a session captured once is reused
    # automatically by later runs — no .env setup and no separate command.
    path = session_state_path(cfg)
    session = SessionAuth(cfg.apple_id, path)
    fresh, reason = session_freshness(session)
    if fresh:
        return build_iris_client(session)      # a live session already on disk
    if Path(path).is_file():
        # A file exists but is stale/expired — say so, then re-capture below.
        print(f"saved App Store Connect session is not usable ({reason}); "
              f"re-capturing", file=sys.stderr)
    if pi.deploy.skip_session and await asc.find_app_id(pi.app.bundle_id) is not None:
        # app exists and PUSH_SESSION won't run -> genuinely no session needed.
        # An existing app whose input still wants the privacy phase (skip_session
        # False) falls through to capture below — app creation is not the only
        # caller that needs a live session; App Privacy does too.
        return None

    # Fastest, least disruptive recovery: read straight from the user's own,
    # already-open Chrome (Keychain-decrypted, on disk) — no new browser
    # window, no interactive wait, succeeds immediately whenever they're
    # already logged in. This is a blocking subprocess+SQLite read, so it runs
    # off the event loop.
    if await asyncio.to_thread(chrome_session.recover, path):
        print("recovered session directly from your open Chrome", file=sys.stderr)
        return build_iris_client(session)

    if cfg.apple_session_capture:
        # 30-day device-trust path FIRST: if the dedicated profile is still
        # trusted, this re-mints a session with no human and no 2FA. Only when
        # the trust has lapsed (~30 days) does it fall through to a login.
        iris = await _refresh_trusted_session(cfg, path)
        if iris is not None:
            return iris
        iris = await _login_trusted_profile(cfg, pi, path)
        if iris is not None:
            return iris
    return await _capture_session_via_paste(cfg, path)


async def _refresh_trusted_session(cfg: Config, out: str) -> IrisClient | None:
    """The 30-day trust path: silently re-mint a session from the persisted,
    Apple-trusted dedicated Chrome profile — no human, no 2FA. Returns a client on
    success, or None (never trusted yet, or trust lapsed) so the caller falls back
    to an interactive login that re-establishes the trust."""
    from .execution.auth import capture_session
    from .execution.auth.session import SessionAuthUnavailable as _Unavail

    if not Path(cfg.apple_debug_profile_dir).is_dir():
        return None  # profile never created → no device trust to refresh from
    print(
        "refreshing the App Store Connect session from the trusted Chrome "
        "profile (no login needed while Apple's ~30-day device trust holds)…",
        file=sys.stderr)
    try:
        n = await capture_session.refresh_trusted_session(
            out,
            user_data_dir=cfg.apple_debug_profile_dir,
            port=cfg.apple_debug_port,
            refresh_timeout=cfg.apple_trust_refresh_timeout_seconds)
    except _Unavail as e:
        print(f"trusted refresh unavailable ({e})", file=sys.stderr)
        return None
    print(f"session refreshed from device trust ({n} cookies) → {out}", file=sys.stderr)
    return build_iris_client(SessionAuth(cfg.apple_id, out))


async def _login_trusted_profile(cfg: Config, pi: PipelineInput,
                                 out: str) -> IrisClient | None:
    """Interactive login IN THE DEDICATED PROFILE, which is what makes future runs
    refreshable: signing in there and trusting the browser stores Apple's ~30-day
    device trust in that profile, so `_refresh_trusted_session` can re-mint
    sessions headlessly until it lapses. Returns a client on success, None to let
    the caller fall back to paste."""
    from .execution.auth import capture_session
    from .execution.auth.session import SessionAuthUnavailable as _Unavail

    print(
        f"\nApp {pi.app.bundle_id!r} has no record yet and will be CREATED, which "
        f"needs an App Store Connect session.\n"
        f"A dedicated Chrome window will open — sign in to "
        f"appstoreconnect.apple.com and CHECK \"Trust\" so this device is "
        f"remembered for ~30 days (up to {cfg.apple_login_timeout_seconds:.0f}s). "
        f"After this one login, future runs refresh with no prompt.",
        file=sys.stderr)
    try:
        n = await capture_session.capture_session(
            out,
            user_data_dir=cfg.apple_debug_profile_dir,
            port=cfg.apple_debug_port,
            login_timeout=cfg.apple_login_timeout_seconds)
    except _Unavail as e:
        print(f"session login unavailable ({e}); falling back to paste",
              file=sys.stderr)
        return None
    print(f"session captured ({n} cookies) → {out}", file=sys.stderr)
    return build_iris_client(SessionAuth(cfg.apple_id, out))


async def _capture_session_via_paste(cfg: Config, out: str) -> IrisClient | None:
    """Fallback for a headless box or disabled capture: paste a Cookie header
    from a browser already signed in to appstoreconnect.apple.com."""
    from .execution.auth.session import write_session_from_cookie_header

    print(
        "\nPaste the Cookie header from a browser already signed in to "
        "appstoreconnect.apple.com:\n"
        "  DevTools → Network → any request to that host → Request Headers → Cookie\n"
        "Press Enter with no input to skip creation (existing apps are still reused).",
        file=sys.stderr)
    try:
        header = input("Cookie: ").strip()
    except EOFError:                            # non-interactive stdin (CI, piped)
        header = ""
    if not header:
        return None
    n = write_session_from_cookie_header(header, out)
    print(f"session saved ({n} cookies) → {out}", file=sys.stderr)
    return build_iris_client(SessionAuth(cfg.apple_id, out))


async def ensure_app_stage(asc: AscClient, iris: IrisClient | None,
                           pi: PipelineInput,
                           name_from_agent1=None) -> str:
    """Verify the app exists (create it via Iris if not) and return its id.

    Runs concurrently with manufacture_stage. `name_from_agent1` is awaited only
    when a record actually has to be created — an existing app is found by one
    GET and never waits, so the overlap with manufacture is unchanged for every
    run after the first."""
    return await ensure_app(
        asc, iris,
        bundle_id=pi.app.bundle_id, name=pi.app.name, name_from_agent1=name_from_agent1,
        sku=pi.app.sku, primary_locale=pi.app.primary_locale, platform=pi.app.platform,
        version_string=pi.app.version_string)


async def manufacture_stage(client: LLMClient, pi: PipelineInput, max_attempts: int,
                            content_temperature: float | None = None,
                            privacy_temperature: float = 0.0,
                            name_ready=None) -> dict:
    # Copyright formatting lives in generation/field_normalizer.py, inside the graph —
    # doing it here as well meant the same field was built twice, two ways.
    concept = to_concept(pi)
    try:
        out = await run_manufacture(client, concept, max_attempts=max_attempts,
                                    content_temperature=content_temperature,
                                    privacy_temperature=privacy_temperature,
                                    name_ready=name_ready)
    except NvidiaError as e:
        # A hard LLM failure (5xx exhausted, key pool exhausted, malformed stream)
        # escapes the graph as NvidiaError. Convert it to the same human-gated
        # manufacture halt as a validation failure, so both entrypoints exit
        # EXIT_MANUFACTURE with a message instead of an unhandled traceback.
        raise PipelineHalt("manufacture", [f"LLM call failed: {e}"]) from e
    if out["submission"] is None:
        raise PipelineHalt("manufacture", [f"{f.field}: {f.message}" for f in out["findings"]])
    return out["submission"]


def shape_stage(submission: dict, pi: PipelineInput) -> dict:
    return to_deploy_plan(
        submission,
        primary_category=pi.app.primary_category,
        content_rights=pi.legal.content_rights_declaration,
        uses_non_exempt_encryption=pi.legal.uses_non_exempt_encryption,
        manual_submit=pi.deploy.manual_submit,
        skip_session=pi.deploy.skip_session,
        platform=pi.app.platform,
        products=pi.products.model_dump(),
        media=pi.media.model_dump(),
        review=pi.review.model_dump(),
    )


async def deploy_stage(
    plan: dict,
    bundle_id: str,
    store: JobStore,
    handlers: dict[Phase, Handler],
    max_attempts_per_phase: int,
    job_id: str | None = None,
    app_id: str | None = None,
) -> Job:
    # Deterministic id per (app, version, platform). This is the whole fix for
    # "does a new deployment resume the last one": with the old random id, every
    # run inserted a brand-new job at VALIDATE and any prior progress was
    # orphaned, so resume was unreachable from the normal entrypoint. A stable id
    # means the SAME deployment maps to the SAME row, and the block below decides
    # resume-vs-fresh from that row's state. An explicit job_id (tests) still wins.
    job_id = job_id or _deploy_job_id(bundle_id, plan)
    payload = {"plan": plan, "bundle_id": bundle_id}
    # Seed the app id resolved by ensure_app_stage so PUSH_API skips the lookup;
    # left absent, push_api_handler still finds-or-halts as before (resume-safe).
    if app_id:
        payload["app_id"] = app_id

    existing = store.get(job_id)
    if existing is None:
        store.create(job_id, payload)
        log.info("deploy: no prior job for %s — fresh deployment (job %s)",
                 job_id, job_id)
    else:
        job = _prime_resume(existing, payload)
        store.save(job)
        log.info("deploy: prior job found (%s at %s, attempt %d) — resuming at %s (job %s)",
                 existing.status.value, existing.phase.value, existing.attempt_count,
                 job.phase.value, job_id)
    return await run_phases(job_id, store, handlers, max_attempts_per_phase)


async def resume_deploy(job_id: str, store: JobStore, handlers: dict[Phase, Handler],
                        max_attempts_per_phase: int) -> Job:
    """Continue a halted job FROM the phase it stopped at — the already-completed
    earlier phases are NOT re-run.

    This is the difference between `resume --job` and a fresh `run` from the form:
    a `run` re-shapes the plan and rewinds to the first phase (via deploy_stage /
    _prime_resume) so a metadata change made in the form actually re-applies; a
    resume trusts the stored plan and only presses on from where the halt was, so
    fixing the halt cause (an expired session, a privacy gate) and resuming does
    not repeat the whole PUSH_API metadata push. run_phases already re-enters at
    job.phase; all this does is clear a halt/failure so it isn't returned as-is."""
    job = store.get(job_id)
    if job is None:
        raise KeyError(f"job {job_id!r} not found")
    # A HaltForHuman leaves status HALTED; a retry-exhausted phase leaves it
    # FAILED (which run_phases would return untouched). Clear either so the runner
    # re-enters — but KEEP job.phase, so it resumes at the halted phase, not the
    # first one. The halted phase itself re-runs (it never completed); every
    # handler is idempotent, so that is safe.
    if job.status in (Status.HALTED, Status.FAILED):
        job.status = Status.PENDING
        job.attempt_count = 0
        job.last_error = None
        store.save(job)
    return await run_phases(job_id, store, handlers, max_attempts_per_phase)


def _deploy_job_id(bundle_id: str, plan: dict) -> str:
    """Stable job id for one deployment target. Same app + version + platform =>
    same row, so a re-run finds the prior job instead of orphaning it."""
    return f"deploy:{bundle_id}:{plan['version']['versionString']}:{plan['platform']}"


def _prime_resume(job: Job, new_payload: dict) -> Job:
    """Turn a found prior job into a resumable one for THIS run.

    The operator may have fixed the input since the halt, so the freshly-shaped
    plan/app_id overlay the stored payload — but version_id (recorded by a prior
    PUSH_API) is preserved so the run still knows its version.

    The re-run ALWAYS re-enters from the first phase, not the phase the prior run
    stopped at. Every phase is an idempotent read-back reconcile, so re-running
    already-done work is cheap — and it is the only way an input fix that belongs
    to an EARLIER phase actually lands. Concretely: a subscription's review
    screenshot is uploaded in PUSH_API; if a prior run halted later (PUSH_SESSION,
    a session-auth gate) and we resumed at that stored phase, the newly-added
    screenshot would be skipped forever and the subscription would sit
    MISSING_METADATA. Rewinding to the start closes that hole; the counter reset
    also un-sticks a terminal FAILED so the runner re-enters instead of returning
    it as-is.
    """
    merged = {**job.payload, **new_payload}
    if not new_payload.get("app_id") and job.payload.get("app_id"):
        merged["app_id"] = job.payload["app_id"]
    job.payload = merged
    job.phase = PHASE_ORDER[0]
    job.attempt_count = 0
    job.status = Status.PENDING
    job.last_error = None
    return job


async def _ensure_build_attached(client, app_id: str, version_id: str, version_string: str,
                                 *, wait: bool, interval: float, timeout: float) -> str | None:
    """Attach a submittable build to the version, mirroring fastlane's
    select_build: pick the newest VALID build, and — when the only build is still
    PROCESSING and `wait` is set — poll until it finishes (fastlane's
    wait_for_build_processing) before attaching. Returns None on success, or a
    precise reason string naming the exact blocker (never uploaded / still
    processing / failed) so the caller halts with that instead of Apple's opaque
    'the build ... was not found' 409."""
    if await client.ensure_build_selected(app_id, version_id, version_string):
        return None  # already attached, or a VALID build was just attached
    # No VALID build to attach — diagnose the newest build's state precisely.
    build = await client.newest_build(app_id, version_string)
    if wait and build and build.get("state") == "PROCESSING":
        build = await wait_for_build_valid(client, app_id, version_string, interval, timeout)
        if build and build.get("state") == "VALID":
            await client.attach_build(version_id, build["id"])
            return None
    if build is None:
        return (f"no build uploaded for version {version_string} — a review submission "
                f"needs a binary, which no API can upload; build and upload it via "
                f"Xcode/Transporter, then re-run submit")
    if build.get("state") == "PROCESSING":
        return (f"build {build['id']} for version {version_string} is still PROCESSING "
                f"(Apple has not finished processing the upload) — re-run submit once it "
                f"is VALID, or pass --wait to block until it finishes")
    return (f"build {build['id']} for version {version_string} is {build.get('state')} "
            f"(not VALID) — upload a new build via Xcode/Transporter, then re-run submit")


def _count(items: list[str], noun: str) -> str:
    """"1 subscription is" / "2 subscriptions are" — the sentence has to read
    correctly either way, because a blocker nobody reads is a blocker nobody fixes."""
    return f"1 {noun} is" if len(items) == 1 else f"{len(items)} {noun}s are"


async def _product_review_versions(client, app_id: str, plan: dict):
    """Every product version that must ride the app version's review submission, as
    (relationship, resource type, version id) triples.

    Apple will not review a first subscription or in-app purchase on its own — each
    is submitted WITH the app version — and a subscription additionally needs its
    GROUP version when the group has no approved version ("SubscriptionVersion <id>
    must be submitted with its subscription group version"). The product's own state
    is never the signal: a subscription sits at MISSING_METADATA until its first
    version is submitted, which is the deadlock this used to walk into. The group
    version is listed first so it is attached before the subscription versions that
    make Apple want it.
    """
    prods = (plan or {}).get("products") or {}
    subs = prods.get("subscriptions") or []
    iaps = prods.get("in_app_purchases") or []
    out: list[tuple[str, str, str]] = []
    if subs:
        group_id = await client.find_subscription_group(app_id, prods.get("subscription_group", ""))
        sub_versions = []
        for p in subs:
            sub_id = await client.find_subscription(group_id, p["product_id"]) if group_id else None
            cv = await client.subscription_current_version(sub_id) if sub_id else None
            if cv and cv[1] in client.PRODUCT_VERSION_SUBMITTABLE:
                sub_versions.append(("subscriptionVersion", "subscriptionVersions", cv[0]))
        if sub_versions and group_id:
            gv = await client.subscription_group_current_version(group_id)
            if gv and gv[1] in client.PRODUCT_VERSION_SUBMITTABLE:
                out.append(("subscriptionGroupVersion", "subscriptionGroupVersions", gv[0]))
        out += sub_versions
    for p in iaps:
        iap_id = await client.find_in_app_purchase(app_id, p["product_id"])
        cv = await client.in_app_purchase_current_version(iap_id) if iap_id else None
        if cv and cv[1] in client.PRODUCT_VERSION_SUBMITTABLE:
            out.append(("inAppPurchaseVersion", "inAppPurchaseVersions", cv[0]))
    return out


async def _subscription_blockers(client, app_id: str, plan: dict) -> list[str]:
    """Reasons a plan's subscriptions can't be submitted with the app version. It
    does NOT gate on the subscription's own `state`: a first auto-renewable
    subscription sits at MISSING_METADATA until it is submitted WITH a version, so
    gating on that state blocked the very submit that clears it — the deadlock this
    replaces. A subscription blocks only if PUSH_API never created it, or if Apple
    is genuinely still missing a metadata piece (read from its resources)."""
    prods = (plan or {}).get("products") or {}
    subs = prods.get("subscriptions") or []
    if not subs:
        return []
    group_id = await client.find_subscription_group(app_id, prods.get("subscription_group", ""))
    if not group_id:
        return [f"subscription group {prods.get('subscription_group')!r} does not exist "
                f"in App Store Connect — re-run deploy so PUSH_API creates it"]
    absent: list[str] = []
    incomplete: list[tuple[str, list[str]]] = []
    for p in subs:
        sub_id = await client.find_subscription(group_id, p["product_id"])
        if not sub_id:
            absent.append(p["product_id"])
            continue
        gaps = await client.subscription_metadata_gaps(sub_id)
        if gaps:
            incomplete.append((p["product_id"], gaps))
    out: list[str] = []
    if absent:
        out.append(f"{_count(absent, 'subscription')} do not exist in App Store Connect "
                   f"({', '.join(absent)}) — re-run deploy so PUSH_API creates them")
    for pid, gaps in incomplete:
        out.append(f"subscription {pid} cannot be submitted — Apple is still missing "
                   f"{', '.join(gaps)}. Set the matching products.subscriptions[] field "
                   f"(review_screenshot must be a valid paywall image, min 640x920 px) "
                   f"and re-run deploy")
    return out


async def _submit_preflight(client, app_id: str, version_id: str, plan: dict,
                            *, wait: bool, interval: float, timeout: float) -> None:
    """Verify the two prerequisites Apple enforces for a review submission, so a
    missing one surfaces as a precise halt instead of the opaque 409 the
    reviewSubmissionItems POST would otherwise raise ("the build ... was not
    found", "the appStoreReviewDetail ... was not found"). A processed build is
    selected automatically (fastlane's select_build); nothing here can upload a
    binary."""
    version_string = plan["version"]["versionString"]
    reasons: list[str] = []
    build_problem = await _ensure_build_attached(
        client, app_id, version_id, version_string,
        wait=wait, interval=interval, timeout=timeout)
    if build_problem:
        reasons.append(build_problem)
    else:
        # Export compliance lives on the BUILD, not the version. Apple refuses the
        # review submission ("must provide a value for 'usesNonExemptEncryption'")
        # when neither the API nor the Info.plist has declared it. Set it from the
        # input's legal.uses_non_exempt_encryption on the attached build.
        build_id = await client.version_build_id(version_id)
        if build_id:
            await client.ensure_build_encryption(
                build_id, plan.get("uses_non_exempt_encryption", False))
    # Subscriptions ride along on the version's review submission, but only once
    # Apple has moved each one out of MISSING_METADATA (group display name +
    # localization + App Review screenshot). A MISSING_METADATA subscription is
    # simply not offered by "add for review", which is the failure this reports
    # by product id instead of leaving it to be discovered by hand in ASC.
    reasons += await _subscription_blockers(client, app_id, plan)
    if not await client.has_review_details(version_id):
        blockers = client.review_details_blockers((plan or {}).get("review_details") or {})
        detail = "; ".join(blockers) if blockers else "no review.contact_* fields were provided"
        reasons.append(
            f"appStoreReviewDetail is missing — Apple requires the App Review contact "
            f"before a version can be submitted. Fix: {detail}. Then re-run.")
    if reasons:
        raise PipelineHalt("submit", reasons)


async def submit_stage(client, job: Job, *, wait: bool, interval: float, timeout: float):
    p = job.payload
    app_id, version_id = p.get("app_id"), p.get("version_id")
    if not (app_id and version_id):
        raise PipelineHalt("submit", ["deploy did not record app_id/version_id — run deploy first"])
    await _submit_preflight(client, app_id, version_id, p["plan"],
                            wait=wait, interval=interval, timeout=timeout)
    # Apple requires a first auto-renewable subscription to be submitted WITH the
    # app version: each subscriptionVersion rides the same review submission.
    product_versions = await _product_review_versions(client, app_id, p["plan"])
    submission_id = await client.create_review_submission(
        app_id, p["plan"]["platform"], version_id, product_versions=product_versions)
    # Submission accepted — the version is now in Apple's hands. Read its state once
    # for the report and STOP. We deliberately do NOT poll for READY_FOR_DISTRIBUTION
    # (the LIVE state): that is reached only after Apple's review, which takes days to
    # weeks, so blocking on it would hang the run for the entire review period.
    # "Submitted to review" is the terminal success for this tool.
    state = await client.app_version_state(version_id)
    return submission_id, state


def job_succeeded(job: Job) -> bool:
    return job.status is Status.DONE


def review_submit_blockers(review: dict) -> list[str]:
    """Input-field-named reasons this review contact cannot be submitted, using the
    same mapping deploy uses and the same rule the submit preflight enforces — so a
    run that intends to submit is stopped at input load (before any LLM/Apple call)
    instead of after a full manufacture + deploy. Empty list means submittable."""
    return review_details_blockers(_review_details(review or {}, ""))


# appVersionState buckets, verified against resources/openapi/latest.json
# (AppVersionState, 15 values — all are classified here, nothing falls through).
# Editable: the version can still be changed and is not yet submitted.
_EDITABLE_VERSION_STATES = frozenset({
    "PREPARE_FOR_SUBMISSION", "DEVELOPER_REJECTED", "REJECTED",
    "METADATA_REJECTED", "INVALID_BINARY",
})
# The item is on a review submission and the version is ready to be submitted,
# but the submit itself has not happened — only the submit step remains.
_READY_TO_SUBMIT_STATES = frozenset({"READY_FOR_REVIEW"})
# Already submitted / in Apple's hands / superseded: re-submitting is neither
# needed nor allowed.
_IN_FLIGHT_VERSION_STATES = frozenset({
    "WAITING_FOR_REVIEW", "IN_REVIEW", "PENDING_APPLE_RELEASE",
    "PENDING_DEVELOPER_RELEASE", "PROCESSING_FOR_DISTRIBUTION",
    "READY_FOR_DISTRIBUTION", "ACCEPTED", "WAITING_FOR_EXPORT_COMPLIANCE",
    "REPLACED_WITH_NEW_VERSION",
})


@dataclass
class Progress:
    """Where a version already is in App Store Connect, and the entry point that
    implies. entry is one of:
      FRESH  — no app record yet: full manufacture -> deploy -> submit.
      DEPLOY — app exists, version missing or still editable: full path (the
               deploy reconciles are no-ops for whatever is already correct).
      SUBMIT — version is READY_FOR_REVIEW: skip manufacture + deploy, submit only.
      DONE   — version already submitted / in review / live: nothing to do.
    """
    entry: str
    app_id: str | None
    version_id: str | None
    state: str | None

    def describe(self) -> str:
        if self.entry == "FRESH":
            return "no app record — full create + deploy + submit"
        if self.entry == "DEPLOY":
            where = f"version {self.state}" if self.state else "version not created yet"
            return f"app exists, {where} — deploy (reconcile) + submit"
        if self.entry == "SUBMIT":
            return "version READY_FOR_REVIEW — submit only (skipping manufacture + deploy)"
        return f"version {self.state} — already submitted; nothing to do"


async def assess_progress(asc: AscClient, bundle_id: str, platform: str,
                          version_string: str) -> Progress:
    """Read App Store Connect to decide where an E2E run should start, so an
    interrupted or repeated run skips work that is already done. The deploy
    handlers are idempotent reconciles, so DEPLOY re-runs converge rather than
    duplicate; this adds the coarse skips (whole manufacture/deploy/submit) that
    reconciling alone cannot make."""
    app_id = await asc.find_app_id(bundle_id)
    if app_id is None:
        return Progress("FRESH", None, None, None)
    found = await asc.version_for(app_id, platform, version_string)
    if found is None:
        return Progress("DEPLOY", app_id, None, None)   # app exists, version not yet
    version_id, state = found
    if state in _IN_FLIGHT_VERSION_STATES:
        return Progress("DONE", app_id, version_id, state)
    if state in _READY_TO_SUBMIT_STATES:
        return Progress("SUBMIT", app_id, version_id, state)
    # Editable, or an unrecognized/None state: the safe move is the full deploy +
    # submit — reconciling can only skip no-ops, never over-write correct data.
    return Progress("DEPLOY", app_id, version_id, state)
