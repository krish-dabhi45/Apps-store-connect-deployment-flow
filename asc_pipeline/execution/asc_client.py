"""App Store Connect REST client (JWT auth) with idempotent reconcile plus the
resource resolution/creation needed to actually push metadata.

Reconcile pattern (resume-safe core): read live attributes -> diff against
desired -> skip if already correct -> PATCH only changes -> GET again and verify.

Resolution methods use only endpoints verified present in the vendored spec
(openapi 4.4.1): apps (filter[bundleId]), appInfos, appInfoLocalizations,
appStoreVersions (+ create), appStoreVersionLocalizations (+ create),
ageRatingDeclarations, appPricePoints (filter[territory]) + appPriceSchedules
(POST), territories + appAvailabilities v2 (POST), reviewSubmissions +
reviewSubmissionItems. Transport is injectable for tests.
"""

from __future__ import annotations

import asyncio
import hashlib
import json as _json
import logging
import os
from decimal import Decimal, InvalidOperation

import httpx

from ..halt import RetriableError
from .auth.jwt_token import TokenProvider

log = logging.getLogger(__name__)

PROD_BASE = "https://api.appstoreconnect.apple.com"


def _short(v, cap: int = 60) -> str:
    """A loggable rendering of a field value — long strings (a 4000-char
    description) are elided so reconcile lines stay one line."""
    s = "null" if v in (None, "") else str(v)
    return s if len(s) <= cap else s[: cap - 1] + "…"

# Apple-side failures that are transient by nature: retry in-place rather than
# letting them reach the phase runner, where each one would burn an attempt and
# eventually mark the whole job FAILED. Matches spaceship's with_asc_retry, which
# retries 500/504 and backs off on 429.
SERVER_ERROR_STATUSES = frozenset({500, 502, 503, 504})


def _retry_after_seconds(header: str | None) -> float | None:
    """Seconds from a Retry-After header, or None to fall back to our own backoff.

    RFC 9110 allows either a delta-seconds count or an HTTP-date; only the numeric
    form is honoured here, and a negative or absurd value is ignored rather than
    trusted. None means "we have no instruction from Apple".
    """
    if not header:
        return None
    try:
        seconds = float(header.strip())
    except ValueError:
        return None  # HTTP-date form
    return seconds if 0 <= seconds <= 3600 else None

# appStoreState values in which a version's metadata is still editable.
EDITABLE_STATES = frozenset({
    "PREPARE_FOR_SUBMISSION", "DEVELOPER_REJECTED", "REJECTED",
    "METADATA_REJECTED", "INVALID_BINARY",
})


class ReconcileError(RetriableError):
    """Read-back did not match desired after PATCH."""


def _error_details(body: str) -> str:
    """Flatten an ASC error body into the reasons that matter.

    STATE_ERROR replies bury the actual cause in meta.associatedErrors (e.g.
    "The build associated with appStoreVersions … was not found"); truncating
    the raw JSON cuts those off and leaves only the useless outer title.
    """
    try:
        errors = _json.loads(body).get("errors", [])
    except (ValueError, AttributeError):
        return body[:500]
    parts: list[str] = []
    for e in errors:
        parts.append(e.get("detail") or e.get("title") or e.get("code") or "")
        for assoc in (e.get("meta", {}).get("associatedErrors") or {}).values():
            parts += [a.get("detail") or a.get("title") or "" for a in assoc]
    return " | ".join(p for p in parts if p) or body[:500]


def _error_code(body: str) -> str:
    """The first error's Apple `code` (e.g. 'ENTITY_ERROR.ATTRIBUTE.INVALID.DUPLICATE'),
    or "" if the body is not the standard error shape. The code is the stable
    machine token to branch on — the human `detail` text is not."""
    try:
        errors = _json.loads(body).get("errors", [])
    except (ValueError, AttributeError):
        return ""
    return (errors[0].get("code") or "") if errors else ""


# Apple 409s a POST /v1/appStoreReviewDetails that lacks any of these (and demo
# credentials when demoAccountRequired is true). Mapped to their input field names
# so a blocker points at the exact key to fill.
_REVIEW_CONTACT_FIELDS = {
    "contactFirstName": "review.contact_first_name",
    "contactLastName": "review.contact_last_name",
    "contactEmail": "review.contact_email",
    "contactPhone": "review.contact_phone",
}


def review_details_blockers(attrs: dict) -> list[str]:
    """The specific reasons `attrs` (appStoreReviewDetails attributes) cannot be
    CREATED, each naming the exact input field to fix — empty list means creatable.
    Naming the one missing field (usually the phone) beats a generic 'contact info
    incomplete' that makes the operator re-check all four. One definition, used by
    the deploy push, the submit preflight, and the early input guard alike."""
    problems = [f"{name} is missing" for key, name in _REVIEW_CONTACT_FIELDS.items()
                if not attrs.get(key)]
    phone = attrs.get("contactPhone")
    # Apple: "Preface the phone number with '+' followed by the country code".
    if phone and not str(phone).startswith("+"):
        problems.append(
            f"review.contact_phone ({phone!r}) must start with '+' and the "
            f"country code, e.g. +91...")
    if attrs.get("demoAccountRequired") and not (
            attrs.get("demoAccountName") and attrs.get("demoAccountPassword")):
        problems.append("review.demo_account_name and review.demo_account_password "
                        "are required when demo_account_required is true")
    return problems


class AscApiError(RuntimeError):
    """An Apple ASC API error. `retriable` is the whole point of the class split:
    a 429 or 5xx is transient (Apple asked us to slow down / had a blip) and
    re-running the phase can succeed; a 4xx is deterministic — the SAME request
    will get the SAME answer, so retrying it just burns the phase's attempt budget
    and ends in a confusing FAILED. The phase runner honours this flag: retriable
    errors are re-attempted, non-retriable ones halt cleanly on the first hit with
    Apple's real message. A conflict (409) is the common non-retriable case;
    handlers that can converge it catch AscApiError and re-check before it ever
    reaches the runner."""

    def __init__(self, status: int, body: str):
        super().__init__(f"ASC API {status}: {_error_details(body)}")
        self.status = status
        self.code = _error_code(body)
        self.retriable = status == 429 or status in SERVER_ERROR_STATUSES

    def is_name_duplicate(self) -> bool:
        """Apple rejects an App Store name already taken (by any account) with a
        409 whose code carries DUPLICATE (documented 'DUPLICATE.DIFFERENT_ACCOUNT').
        The name-fallback ladder swallows only THIS 409; every other conflict still
        halts, so a real problem is never hidden behind a silent name swap."""
        return self.status == 409 and "DUPLICATE" in (self.code or "").upper()


class AscClient:
    def __init__(self, token_provider: TokenProvider, base_url: str = PROD_BASE,
                 transport: httpx.BaseTransport | None = None,
                 max_concurrency: int = 10, max_retries: int = 5,
                 max_rate_pauses: int = 8,
                 backoff_seconds: float = 1.0, backoff_cap_seconds: float = 60.0,
                 server_error_delay: float = 3.0, sleep=asyncio.sleep,
                 review_ready_attempts: int = 10, review_ready_interval: float = 15.0,
                 asset_ready_attempts: int = 20, asset_ready_interval: float = 3.0):
        self._tp = token_provider
        self._http = httpx.AsyncClient(base_url=base_url, transport=transport, timeout=30.0)
        # Cap in-flight requests. Locale pushes fan out per locale (see
        # handlers.push_api_handler), so without this a many-locale app fires every
        # request at once and manufactures the 429s handled below. deliver caps the
        # same fan-out at 10 threads (fastlane_core/queue_worker.rb).
        self._sem = asyncio.Semaphore(max_concurrency)
        self._max_retries = max_retries
        # 429 budget, separate from max_retries (which is for 5xx). Doubling from
        # backoff_seconds to the cap, 8 pauses wait out ~3 minutes of a closed
        # limiter — long enough for the burst window a large fan-out trips.
        self._max_rate_pauses = max_rate_pauses
        # Set = requests may run; cleared while a 429 is being waited out.
        self._rate_gate = asyncio.Event()
        self._rate_gate.set()
        self._backoff = backoff_seconds
        self._backoff_cap = backoff_cap_seconds
        self._server_error_delay = server_error_delay
        self._sleep = sleep  # injectable so retry tests run without real waiting
        # fastlane's submit_for_review polls the version into READY_FOR_REVIEW
        # after adding the item and before submitting; these mirror its 10 x 15s.
        self._review_ready_attempts = review_ready_attempts
        self._review_ready_interval = review_ready_interval
        # An uploaded asset processes async (AWAITING_UPLOAD -> UPLOAD_COMPLETE ->
        # COMPLETE / FAILED). A subscription counts its review screenshot only at
        # COMPLETE, so the upload waits this long (20 x 3s = 60s) for Apple to
        # finish before the submit preflight reads the subscription's state.
        self._asset_ready_attempts = asset_ready_attempts
        self._asset_ready_interval = asset_ready_interval

    async def aclose(self) -> None:
        await self._http.aclose()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._tp.token()}",
                "Content-Type": "application/json"}

    async def _request(self, method: str, path: str, *, json: dict | None = None,
                       params: dict | None = None) -> dict:
        """One ASC call, retrying the failures that are transient by nature.

        429 and 5xx are retried in place instead of propagating: every exception
        that reaches the phase runner increments attempt_count, and three of them
        mark the job FAILED (state_machine.run). A rate-limit reply is Apple asking
        us to slow down, not a reason to abandon the deploy.
        """
        delay = self._backoff
        server_errors = rate_pauses = 0
        while True:
            # Apple's limiter is account-wide, so a 429 pauses EVERY in-flight
            # request, not just the one that got it (see _pause_for_rate_limit).
            # Waiting on the gate happens outside the semaphore, like the sleeps
            # below, so a paused request never holds a slot.
            await self._rate_gate.wait()
            async with self._sem:
                r = await self._http.request(method, path, headers=self._headers(),
                                             json=json, params=params)
            if r.status_code == 429:
                # Being told to slow down is not a failed attempt. It gets its own,
                # larger budget: counted against max_retries, a wide fan-out spends
                # the whole allowance in seconds and halts a phase that only needed
                # to wait — which is how a 174-territory price push died at 345/348.
                rate_pauses += 1
                if rate_pauses > self._max_rate_pauses:
                    raise AscApiError(429, f"rate limited by Apple {rate_pauses} times in a "
                                           f"row on {method} {path} — the limiter did not "
                                           f"reopen; re-run to continue where it stopped")
                retry_after = _retry_after_seconds(r.headers.get("Retry-After"))
                await self._pause_for_rate_limit(delay if retry_after is None else retry_after)
                delay = min(delay * 2, self._backoff_cap)
                continue
            if r.status_code in SERVER_ERROR_STATUSES:
                server_errors += 1
                if server_errors >= self._max_retries:
                    raise AscApiError(r.status_code, r.text)
                await self._sleep(self._server_error_delay)
                continue
            if r.status_code >= 400:
                # 4xx: deterministic. AscApiError carries retriable=False, so the
                # phase runner halts cleanly on the first hit instead of retrying a
                # request that will get the identical answer.
                raise AscApiError(r.status_code, r.text)
            return r.json() if r.content else {}

    async def _pause_for_rate_limit(self, seconds: float) -> None:
        """Hold every request in this client for `seconds`.

        Apple rate-limits the whole account, not one call: when one request backs
        off alone the other nine in flight keep hitting the closed limiter, so each
        exhausts its retries against a wall nobody is waiting out. The first 429
        closes the gate and does the sleeping; everyone else simply waits on it and
        retries once it reopens."""
        if not self._rate_gate.is_set():
            await self._rate_gate.wait()   # another request is already waiting it out
            return
        self._rate_gate.clear()
        log.warning("rate limited by Apple — pausing all requests for %.0fs", seconds)
        try:
            await self._sleep(seconds)
        finally:
            self._rate_gate.set()

    async def _get_all(self, path: str, params: dict | None = None) -> tuple[list, list]:
        """GET every page, following JSON:API `links.next`. Returns
        (data items, included items) accumulated across pages. The `next` link is
        an absolute URL, which httpx uses as-is (base_url is ignored for it)."""
        items: list = []
        included: list = []
        data = await self._request("GET", path, params=params)
        items += data.get("data", [])
        included += data.get("included", [])
        nxt = data.get("links", {}).get("next")
        while nxt:
            data = await self._request("GET", nxt)
            items += data.get("data", [])
            included += data.get("included", [])
            nxt = data.get("links", {}).get("next")
        return items, included

    # ---- absence-tolerant reads -------------------------------------------
    # A brand-new app has no manual price and no availability yet; Apple returns
    # 404 (not an empty 200) when you read those "POST-supersede" sub-resources
    # before the first write. That 404 means "not configured", not an error — so
    # the read-before-write reconciles use these variants and treat it as empty,
    # rather than halting the whole deploy phase.

    async def _get_optional(self, path: str, params: dict | None = None) -> dict | None:
        """GET → the JSON body, or None when Apple 404s (resource not yet created)."""
        try:
            return await self._request("GET", path, params=params)
        except AscApiError as e:
            if e.status == 404:
                return None
            raise

    async def _get_all_optional(self, path: str, params: dict | None = None) -> tuple[list, list]:
        """_get_all that treats a 404 as an empty collection."""
        try:
            return await self._get_all(path, params=params)
        except AscApiError as e:
            if e.status == 404:
                return [], []
            raise

    # ---- generic attribute read/write + reconcile -------------------------

    async def get_attributes(self, resource_type: str, resource_id: str) -> dict:
        data = await self._request("GET", f"/v1/{resource_type}/{resource_id}")
        return data.get("data", {}).get("attributes", {})

    async def patch_attributes(self, resource_type: str, resource_id: str, attributes: dict) -> dict:
        """PATCH, returning the attributes Apple echoes back in the 200 body.

        Verified in resources/openapi/latest.json (4.4.1): PATCH on apps,
        appInfoLocalizations, appStoreVersions, appStoreVersionLocalizations and
        ageRatingDeclarations each answer with the full resource, so the caller
        already holds the post-write state and needs no follow-up GET.
        """
        body = {"data": {"type": resource_type, "id": resource_id, "attributes": attributes}}
        data = await self._request("PATCH", f"/v1/{resource_type}/{resource_id}", json=body)
        return data.get("data", {}).get("attributes", {})

    async def reconcile(self, resource_type: str, resource_id: str, desired: dict,
                        current: dict | None = None, verify: bool = False) -> str:
        # Apple stores an unset optional string as null, so "" and null are the
        # same value. Without this, reconciling an empty field would PATCH ""
        # then read back null and falsely report a mismatch, halting the deploy.
        def norm(v):
            return None if v in (None, "") else v

        # `current` lets the caller hand over attributes it already fetched: the
        # collection listers below return every attribute Apple sent, so re-reading
        # one resource at a time is a round trip for data already in memory.
        if current is None:
            current = await self.get_attributes(resource_type, resource_id)
        diff = {k: v for k, v in desired.items() if norm(current.get(k)) != norm(v)}
        if not diff:
            log.info("reconcile %s/%s: skipped (all %d fields unchanged)",
                     resource_type, resource_id, len(desired))
            return "skipped"
        for k, v in diff.items():
            log.info("reconcile %s/%s: updating %s: %s -> %s", resource_type,
                     resource_id, k, _short(current.get(k)), _short(v))
        # The PATCH body IS the read-back. `verify` restores the extra GET for a
        # first live run against real Apple.
        patched = await self.patch_attributes(resource_type, resource_id, diff)
        if verify:
            after = await self.get_attributes(resource_type, resource_id)
        else:
            # Merge the echo over `current`: keys outside the diff were already
            # equal, so falling back to their pre-PATCH value is correct. A partial
            # or empty echo therefore degrades to the old value — which fails the
            # check below — rather than to "absent", which would look like a
            # mismatch on fields nobody touched.
            after = {**current, **patched}
        mismatch = {k: (v, after.get(k)) for k, v in desired.items() if norm(after.get(k)) != norm(v)}
        if mismatch:
            raise ReconcileError(f"{resource_type}/{resource_id} read-back mismatch: {mismatch}")
        return "updated"

    # ---- resource resolution / creation -----------------------------------

    async def find_app_id(self, bundle_id: str) -> str | None:
        data = await self._request("GET", "/v1/apps", params={"filter[bundleId]": bundle_id})
        items = data.get("data", [])
        return items[0]["id"] if items else None

    async def version_for(self, app_id: str, platform: str,
                          version_string: str) -> tuple[str, str | None] | None:
        """(version_id, appVersionState) for the exact versionString + platform,
        or None when that version does not exist yet. This is how a re-run reads
        where a prior E2E actually got to — straight from App Store Connect —
        so it resumes from the real remote state instead of redoing finished work."""
        data = await self._request(
            "GET", f"/v1/apps/{app_id}/appStoreVersions",
            params={"filter[platform]": platform, "filter[versionString]": version_string})
        for it in data.get("data", []):
            attrs = it.get("attributes", {})
            if attrs.get("versionString") == version_string:
                return it["id"], attrs.get("appVersionState")
        return None

    # ---- bundle id registration (public REST — no session) ----------------
    # Registering the bundle ID is the prerequisite for creating an app: the ASC
    # "New App" dialog only offers already-registered identifiers, and the Iris
    # backend validates the bundleId string against them. Both endpoints are
    # public REST (spec-verified: /v1/bundleIds allows GET + POST), so this runs
    # on the same JWT client, no Iris cookies involved.

    async def find_bundle_id_resource(self, identifier: str) -> str | None:
        """The bundleIds resource id for a registered identifier, or None. Note
        this is the bundleIds RESOURCE id, distinct from find_app_id's app id."""
        data = await self._request("GET", "/v1/bundleIds",
                                   params={"filter[identifier]": identifier})
        items = data.get("data", [])
        return items[0]["id"] if items else None

    async def register_bundle_id(self, identifier: str, name: str, platform: str,
                                 seed_id: str | None = None) -> str:
        """POST /v1/bundleIds. `platform` is a BundleIdPlatform enum value
        (IOS/MAC_OS/UNIVERSAL). Returns the new resource id. Idempotency is the
        caller's job — Apple rejects a duplicate identifier — so find first."""
        attributes = {"identifier": identifier, "name": name, "platform": platform}
        if seed_id:
            attributes["seedId"] = seed_id
        data = await self._request("POST", "/v1/bundleIds",
                                   json={"data": {"type": "bundleIds", "attributes": attributes}})
        return data["data"]["id"]

    async def primary_app_info_id(self, app_id: str) -> str:
        data = await self._request("GET", f"/v1/apps/{app_id}/appInfos")
        items = data.get("data", [])
        if not items:
            raise AscApiError(404, f"no appInfos for app {app_id}")
        # Prefer an editable appInfo; fall back to the first.
        for it in items:
            if it.get("attributes", {}).get("appStoreState") in EDITABLE_STATES:
                return it["id"]
        return items[0]["id"]

    async def set_primary_category(self, app_info_id: str, category_id: str) -> None:
        """Reconcile the appInfo's primaryCategory relationship. `category_id`
        is an appCategories id such as "UTILITIES". Apple refuses to attach a
        version to a review submission while this is unset."""
        data = await self._request("GET", f"/v1/appInfos/{app_info_id}",
                                   params={"include": "primaryCategory"})
        rel = ((data.get("data", {}).get("relationships") or {})
               .get("primaryCategory") or {}).get("data") or {}
        if rel.get("id") == category_id:
            return
        await self._request("PATCH", f"/v1/appInfos/{app_info_id}", json={"data": {
            "type": "appInfos", "id": app_info_id,
            "relationships": {"primaryCategory": {
                "data": {"type": "appCategories", "id": category_id}}}}})

    def review_details_blockers(self, attrs: dict) -> list[str]:
        """The specific reasons `attrs` cannot CREATE an appStoreReviewDetail, each
        naming the exact input field to fix — empty list means creatable. Delegates
        to the module-level checker so the deploy push, the submit preflight, and
        the early input guard all apply the identical rule."""
        return review_details_blockers(attrs)

    def review_details_creatable(self, attrs: dict) -> bool:
        """True when `attrs` carries everything Apple requires to CREATE an
        appStoreReviewDetail. PATCHing an existing one has no such minimum."""
        return not review_details_blockers(attrs)

    async def upsert_review_details(self, version_id: str, attrs: dict) -> bool:
        """Create or reconcile the version's appStoreReviewDetail (review
        contact, demo account, notes) — required before the version can join a
        review submission. Returns False when nothing exists yet AND `attrs` is
        missing fields Apple requires for creation: skipping keeps a deploy of
        an incomplete input succeeding (as it did before this push existed)
        instead of burning the phase's retry budget on a guaranteed 409."""
        data = await self._get_optional(
            f"/v1/appStoreVersions/{version_id}/appStoreReviewDetail")
        existing = (data or {}).get("data")
        if not existing:
            if not self.review_details_creatable(attrs):
                return False
            await self._request("POST", "/v1/appStoreReviewDetails", json={"data": {
                "type": "appStoreReviewDetails", "attributes": attrs,
                "relationships": {"appStoreVersion": {
                    "data": {"type": "appStoreVersions", "id": version_id}}}}})
            return True
        await self.reconcile("appStoreReviewDetails", existing["id"], attrs,
                             current=existing.get("attributes", {}))
        return True

    async def has_review_details(self, version_id: str) -> bool:
        """True when the version already has an appStoreReviewDetail. Apple 404s
        the read (→ None) when it was never created — which is exactly what makes
        a review submission 409 with 'appStoreReviewDetail ... was not found'."""
        data = await self._get_optional(
            f"/v1/appStoreVersions/{version_id}/appStoreReviewDetail")
        return bool((data or {}).get("data"))

    async def age_rating_declaration(self, app_info_id: str) -> tuple[str, dict] | None:
        """(id, attributes) of the AppInfo's AgeRatingDeclaration, or None.

        Read ONLY via this appInfo relationship: a direct GET
        /v1/ageRatingDeclarations/{id} is FORBIDDEN (403 — Apple exposes the
        resource through the relationship and PATCH, not a by-id GET). The
        attributes ride along in this response, so reconcile takes them as
        `current` and never attempts the forbidden by-id read."""
        data = await self._request("GET", f"/v1/appInfos/{app_info_id}/ageRatingDeclaration")
        d = data.get("data")
        if not d:
            return None
        return d["id"], d.get("attributes", {})

    async def app_info_localizations(self, app_info_id: str) -> dict[str, tuple[str, dict]]:
        """locale -> (id, attributes). The attributes come free with this response
        (AppInfoLocalizationsResponse carries locale, name, subtitle and the privacy
        URLs), and reconcile takes them as `current`, so writing a locale costs one
        PATCH rather than GET+PATCH+GET."""
        data = await self._request("GET", f"/v1/appInfos/{app_info_id}/appInfoLocalizations")
        return {it["attributes"]["locale"]: (it["id"], it.get("attributes", {}))
                for it in data.get("data", [])}

    async def create_app_info_localization(self, app_info_id: str, locale: str,
                                           attributes: dict) -> tuple[str, dict]:
        body = {"data": {
            "type": "appInfoLocalizations",
            "attributes": {**attributes, "locale": locale},
            "relationships": {"appInfo": {"data": {"type": "appInfos", "id": app_info_id}}},
        }}
        data = await self._request("POST", "/v1/appInfoLocalizations", json=body)
        return data["data"]["id"], data["data"].get("attributes", {})

    async def editable_version_id(self, app_id: str, platform: str) -> tuple[str, dict] | None:
        """(id, attributes) of the first editable version, or None. The attributes
        include versionString, copyright and releaseType — everything the version
        reconcile diffs against — so no follow-up read is needed."""
        data = await self._request(
            "GET", f"/v1/apps/{app_id}/appStoreVersions",
            params={"filter[platform]": platform},
        )
        for it in data.get("data", []):
            if it.get("attributes", {}).get("appStoreState") in EDITABLE_STATES:
                return it["id"], it.get("attributes", {})
        return None

    async def find_version_by_string(self, app_id: str, platform: str,
                                     version_string: str) -> tuple[str, dict] | None:
        """(id, attributes) of the version with this exact versionString on the
        platform, in ANY state — or None if it does not exist. `editable_version_id`
        filters by state and so cannot tell 'no such version' from 'exists but
        frozen' (submitted / in review / live); this closes that gap, letting the
        caller skip an already-published version instead of trying to re-create it."""
        data = await self._request(
            "GET", f"/v1/apps/{app_id}/appStoreVersions",
            params={"filter[platform]": platform},
        )
        for it in data.get("data", []):
            if it.get("attributes", {}).get("versionString") == version_string:
                return it["id"], it.get("attributes", {})
        return None

    async def create_version(self, app_id: str, platform: str,
                             version_string: str) -> tuple[str, dict]:
        body = {"data": {
            "type": "appStoreVersions",
            "attributes": {"platform": platform, "versionString": version_string},
            "relationships": {"app": {"data": {"type": "apps", "id": app_id}}},
        }}
        data = await self._request("POST", "/v1/appStoreVersions", json=body)
        return data["data"]["id"], data["data"].get("attributes", {})

    async def version_localizations(self, version_id: str) -> dict[str, tuple[str, dict]]:
        """locale -> (id, attributes). AppStoreVersionLocalizationsResponse carries
        every writable field (description, keywords, promotionalText, whatsNew,
        marketingUrl, supportUrl), so this one call is a complete substitute for
        reconcile's opening read on each locale."""
        data = await self._request(
            "GET", f"/v1/appStoreVersions/{version_id}/appStoreVersionLocalizations")
        return {it["attributes"]["locale"]: (it["id"], it.get("attributes", {}))
                for it in data.get("data", [])}

    async def create_version_localization(self, version_id: str, locale: str,
                                          attributes: dict) -> tuple[str, dict]:
        body = {"data": {
            "type": "appStoreVersionLocalizations",
            "attributes": {**attributes, "locale": locale},
            "relationships": {"appStoreVersion": {"data": {"type": "appStoreVersions", "id": version_id}}},
        }}
        data = await self._request("POST", "/v1/appStoreVersionLocalizations", json=body)
        return data["data"]["id"], data["data"].get("attributes", {})

    async def app_version_state(self, version_id: str) -> str | None:
        attrs = await self.get_attributes("appStoreVersions", version_id)
        return attrs.get("appVersionState")

    # ---- pricing (appPriceSchedules) --------------------------------------
    # A price tier is an AppPricePointV3 identified by its decimal `customerPrice`
    # in a territory — there is nothing free-specific about it. Setting a price is
    # a POST /v1/appPriceSchedules that SUPERSEDES the app's schedule (it is not a
    # PATCH-reconcile), so the handler guards it: only create when the desired
    # amount is not already the app's manual price.

    async def resolve_price_point_id(self, app_id: str, territory: str, customer_price: str) -> str | None:
        """The appPricePoints id whose customerPrice equals `customer_price` in
        `territory`. Compared as Decimal so "4.99" == "4.990". None if no tier
        matches (caller must not guess a price)."""
        try:
            target = Decimal(customer_price)
        except InvalidOperation as e:
            raise AscApiError(400, f"invalid price amount {customer_price!r}") from e
        items, _ = await self._get_all(
            f"/v1/apps/{app_id}/appPricePoints",
            params={"filter[territory]": territory,
                    "fields[appPricePoints]": "customerPrice", "limit": 200},
        )
        for it in items:
            cp = it.get("attributes", {}).get("customerPrice")
            try:
                if cp is not None and Decimal(cp) == target:
                    return it["id"]
            except InvalidOperation:
                continue
        return None

    async def current_base_price(self, app_id: str, base_territory: str) -> str | None:
        """The customerPrice currently set as the manual price in `base_territory`,
        or None when the app has no schedule / no manual price there. Matched by
        the price point's own territory so a coincidentally-equal price in another
        territory can't be mistaken for this one."""
        sched = await self._get_optional(f"/v1/apps/{app_id}/appPriceSchedule")
        sid = (sched or {}).get("data", {}).get("id")
        if not sid:
            return None            # new app: no price schedule yet
        # Both relationships are read, so both are named in `include` and each is
        # read off the resource that owns it: the TERRITORY off the appPrice, the
        # amount off the included appPricePoint. Asking for the point alone and
        # looking for its territory returns nothing — Apple sends an included
        # resource with no relationships block, and a sparse fieldset does not add
        # one — so this read always answered "no price", and the deploy re-POSTed
        # the whole price schedule on every single run.
        items, included = await self._get_all_optional(
            f"/v1/appPriceSchedules/{sid}/manualPrices",
            params={"include": "appPricePoint,territory",
                    "fields[appPricePoints]": "customerPrice", "limit": 200},
        )
        by_id = {i["id"]: i for i in included}
        for p in items:
            rels = p.get("relationships", {})
            terr = ((rels.get("territory") or {}).get("data") or {}).get("id")
            if terr != base_territory:
                continue
            pid = ((rels.get("appPricePoint") or {}).get("data") or {}).get("id")
            return by_id.get(pid, {}).get("attributes", {}).get("customerPrice")
        return None

    async def create_app_price_schedule(self, app_id: str, base_territory: str,
                                        price_point_id: str, start_date: str | None = None) -> str:
        """POST a schedule with one manual price. The inline appPrices resource is
        referenced from `manualPrices` by a client-minted local id (Apple resolves
        it server-side).

        startDate is OMITTED for the base price (effective immediately). Apple
        rejects a today/past startDate with 409 INVALID_START_DATE — an explicit
        startDate is only valid for a genuinely FUTURE scheduled price change, so we
        send one only when the caller passes a real future date."""
        price_id = "${local-manual-price-1}"
        price_resource = {
            "type": "appPrices",
            "id": price_id,
            "relationships": {"appPricePoint": {
                "data": {"type": "appPricePoints", "id": price_point_id}}},
        }
        if start_date:
            price_resource["attributes"] = {"startDate": start_date}
        body = {
            "data": {
                "type": "appPriceSchedules",
                "relationships": {
                    "app": {"data": {"type": "apps", "id": app_id}},
                    "baseTerritory": {"data": {"type": "territories", "id": base_territory}},
                    "manualPrices": {"data": [{"type": "appPrices", "id": price_id}]},
                },
            },
            "included": [price_resource],
        }
        data = await self._request("POST", "/v1/appPriceSchedules", json=body)
        return data["data"]["id"]

    # ---- availability (appAvailabilities v2) ------------------------------
    # POST /v2/appAvailabilities also supersedes (no PATCH on the resource), so the
    # handler only creates when the desired territory set / new-territory flag
    # differs from what is live.

    async def all_territory_ids(self) -> list[str]:
        items, _ = await self._get_all("/v1/territories", params={"limit": 200})
        return [it["id"] for it in items]

    async def current_availability(self, app_id: str) -> tuple[str | None, set[str], bool]:
        """(availability id or None, set of territory ids where available, the
        availableInNewTerritories flag).

        A brand-new app has no appAvailabilityV2 resource yet, and Apple signals
        that with a 404 (not an empty 200). Treat the 404 as "availability unset"
        — same result as an empty body — so the deploy CREATES availability rather
        than halting the phase on it."""
        avail = await self._get_optional(f"/v1/apps/{app_id}/appAvailabilityV2")
        data = (avail or {}).get("data")
        if not data:
            return None, set(), False
        aid = data["id"]
        new_terr = bool(data.get("attributes", {}).get("availableInNewTerritories"))
        items, _ = await self._get_all(
            f"/v2/appAvailabilities/{aid}/territoryAvailabilities",
            params={"include": "territory", "fields[territories]": "",
                    "fields[territoryAvailabilities]": "available,territory", "limit": 200},
        )
        available: set[str] = set()
        for ta in items:
            if ta.get("attributes", {}).get("available"):
                tid = ta.get("relationships", {}).get("territory", {}).get("data", {}).get("id")
                if tid:
                    available.add(tid)
        return aid, available, new_terr

    async def create_app_availability(self, app_id: str, territory_ids: list[str],
                                      available_in_new_territories: bool) -> str:
        """POST availability with an inline territoryAvailabilities per territory
        (each available=true), referenced by a client-minted `${local-<terr>}` id."""
        linkages = []
        included = []
        for tid in territory_ids:
            local = "${local-" + tid.lower() + "}"
            linkages.append({"type": "territoryAvailabilities", "id": local})
            included.append({
                "type": "territoryAvailabilities",
                "id": local,
                "attributes": {"available": True},
                "relationships": {"territory": {
                    "data": {"type": "territories", "id": tid}}},
            })
        body = {
            "data": {
                "type": "appAvailabilities",
                "attributes": {"availableInNewTerritories": available_in_new_territories},
                "relationships": {
                    "app": {"data": {"type": "apps", "id": app_id}},
                    "territoryAvailabilities": {"data": linkages},
                },
            },
            "included": included,
        }
        data = await self._request("POST", "/v2/appAvailabilities", json=body)
        return data["data"]["id"]

    # ---- in-app purchases (products + prices) ------------------------------
    # A one-time IAP: create the product (/v2/inAppPurchases), find the price point
    # whose customerPrice matches, then POST a price schedule. Endpoints + shapes
    # verified live against a real account. Idempotent: find-by-productId first.

    @staticmethod
    def _match_price_point(items: list, customer_price: str) -> str | None:
        """The price-point id whose customerPrice equals `customer_price` (Decimal
        compare so "4.99" == "4.990"). None if no tier matches — the caller must
        never guess a price."""
        try:
            target = Decimal(customer_price)
        except InvalidOperation:
            return None
        for it in items:
            cp = it.get("attributes", {}).get("customerPrice")
            try:
                if cp is not None and Decimal(cp) == target:
                    return it["id"]
            except InvalidOperation:
                continue
        return None

    async def find_in_app_purchase(self, app_id: str, product_id: str) -> str | None:
        data = await self._request("GET", f"/v1/apps/{app_id}/inAppPurchasesV2",
                                   params={"filter[productId]": product_id})
        items = data.get("data", [])
        return items[0]["id"] if items else None

    async def create_in_app_purchase(self, app_id: str, name: str, product_id: str,
                                     iap_type: str) -> str:
        """POST /v2/inAppPurchases. iap_type is CONSUMABLE / NON_CONSUMABLE /
        NON_RENEWING_SUBSCRIPTION."""
        body = {"data": {"type": "inAppPurchases",
            "attributes": {"name": name, "productId": product_id, "inAppPurchaseType": iap_type},
            "relationships": {"app": {"data": {"type": "apps", "id": app_id}}}}}
        data = await self._request("POST", "/v2/inAppPurchases", json=body)
        return data["data"]["id"]

    async def resolve_iap_price_point_id(self, iap_id: str, territory: str,
                                         customer_price: str) -> str | None:
        items, _ = await self._get_all(f"/v2/inAppPurchases/{iap_id}/pricePoints",
                                       params={"filter[territory]": territory, "limit": 200})
        return self._match_price_point(items, customer_price)

    async def iap_has_price(self, iap_id: str) -> bool:
        """Whether the IAP already has a manual price (idempotency guard — the POST
        supersedes, but skipping a no-op avoids a needless write).

        Reads the schedule's manualPrices, NOT the `iapPriceSchedule` to-one
        relationship: that relationship endpoint returns empty even when a priced
        schedule exists (verified live — it made this guard always report False and
        re-supersede on every resume). The schedule id equals the IAP id."""
        data = await self._get_optional(
            f"/v1/inAppPurchasePriceSchedules/{iap_id}/manualPrices", params={"limit": "1"})
        return bool(data and data.get("data"))

    async def create_iap_price_schedule(self, iap_id: str, base_territory: str,
                                        price_point_id: str) -> str:
        """POST an IAP price schedule with one manual price (effective now — no
        startDate, same rule as the app base price)."""
        price_id = "${iap-manual-price}"
        body = {"data": {"type": "inAppPurchasePriceSchedules",
            "relationships": {
                "inAppPurchase": {"data": {"type": "inAppPurchases", "id": iap_id}},
                "baseTerritory": {"data": {"type": "territories", "id": base_territory}},
                "manualPrices": {"data": [{"type": "inAppPurchasePrices", "id": price_id}]}}},
            "included": [{"type": "inAppPurchasePrices", "id": price_id,
                "relationships": {"inAppPurchasePricePoint": {
                    "data": {"type": "inAppPurchasePricePoints", "id": price_point_id}}}}]}
        data = await self._request("POST", "/v1/inAppPurchasePriceSchedules", json=body)
        return data["data"]["id"]

    # ---- subscriptions (group -> product -> price) -------------------------
    # An auto-renewable subscription: a group, then a subscription with its billing
    # period, then a price. The price uses planType UPFRONT (the plan a period-length
    # subscription defaults to, available in all territories) and an UPFRONT price
    # point — verified live; MONTHLY is only for installment plans on longer terms.

    async def find_subscription_group(self, app_id: str, reference_name: str) -> str | None:
        data = await self._request("GET", f"/v1/apps/{app_id}/subscriptionGroups",
                                   params={"filter[referenceName]": reference_name})
        items = data.get("data", [])
        return items[0]["id"] if items else None

    async def create_subscription_group(self, app_id: str, reference_name: str) -> str:
        body = {"data": {"type": "subscriptionGroups",
            "attributes": {"referenceName": reference_name},
            "relationships": {"app": {"data": {"type": "apps", "id": app_id}}}}}
        data = await self._request("POST", "/v1/subscriptionGroups", json=body)
        return data["data"]["id"]

    async def find_subscription(self, group_id: str, product_id: str) -> str | None:
        data = await self._request("GET", f"/v1/subscriptionGroups/{group_id}/subscriptions",
                                   params={"filter[productId]": product_id})
        items = data.get("data", [])
        return items[0]["id"] if items else None

    async def find_subscription_in_app(self, app_id: str, product_id: str) -> str | None:
        """A subscription's productId is unique per APP, but subscriptions hang off
        groups and the filter endpoint is group-scoped — so a subscription created
        in another group of the SAME app is invisible to find_subscription(group).
        Search every group. Returns the subscription id, or None if the app has no
        subscription with this productId (it may still exist in another app, which
        is a collision no lookup here can resolve)."""
        groups, _ = await self._get_all_optional(f"/v1/apps/{app_id}/subscriptionGroups")
        for g in groups:
            sub_id = await self.find_subscription(g["id"], product_id)
            if sub_id:
                return sub_id
        return None

    async def create_subscription(self, group_id: str, name: str, product_id: str,
                                  period: str) -> str:
        """POST /v1/subscriptions. period is ONE_WEEK / ONE_MONTH / TWO_MONTHS /
        THREE_MONTHS / SIX_MONTHS / ONE_YEAR."""
        body = {"data": {"type": "subscriptions",
            "attributes": {"name": name, "productId": product_id, "subscriptionPeriod": period},
            "relationships": {"group": {"data": {"type": "subscriptionGroups", "id": group_id}}}}}
        data = await self._request("POST", "/v1/subscriptions", json=body)
        return data["data"]["id"]

    async def subscription_has_availability(self, sub_id: str) -> bool:
        data = await self._get_optional(f"/v1/subscriptions/{sub_id}/subscriptionAvailability")
        return bool(data and data.get("data"))

    async def create_subscription_availability(self, sub_id: str, territory_ids: list[str],
                                               available_in_new_territories: bool = True) -> str:
        """POST the subscription's territory availability. REQUIRED before pricing:
        it is what enables the default UPFRONT plan in those territories. Verified
        live — without it, create_subscription_price 409s (UNSUPPORTED_TERRITORY /
        no plan availability exists)."""
        body = {"data": {"type": "subscriptionAvailabilities",
            "attributes": {"availableInNewTerritories": available_in_new_territories},
            "relationships": {
                "subscription": {"data": {"type": "subscriptions", "id": sub_id}},
                "availableTerritories": {"data": [
                    {"type": "territories", "id": t} for t in territory_ids]}}}}
        data = await self._request("POST", "/v1/subscriptionAvailabilities", json=body)
        return data["data"]["id"]

    async def resolve_subscription_price_point_id(self, sub_id: str, territory: str,
                                                  customer_price: str,
                                                  plan_type: str = "UPFRONT") -> str | None:
        items, _ = await self._get_all(
            f"/v1/subscriptions/{sub_id}/pricePoints",
            params={"filter[territory]": territory, "filter[planType]": plan_type, "limit": 200})
        return self._match_price_point(items, customer_price)

    async def create_subscription_price(self, sub_id: str, price_point_id: str,
                                        plan_type: str = "UPFRONT") -> str:
        """POST the subscription's price. planType must match the price point's plan
        (UPFRONT for a standard period-length subscription)."""
        body = {"data": {"type": "subscriptionPrices",
            "attributes": {"planType": plan_type},
            "relationships": {
                "subscription": {"data": {"type": "subscriptions", "id": sub_id}},
                "subscriptionPricePoint": {"data": {"type": "subscriptionPricePoints", "id": price_point_id}}}}}
        data = await self._request("POST", "/v1/subscriptionPrices", json=body)
        return data["data"]["id"]

    async def subscription_prices(self, sub_id: str,
                                  plan_type: str = "UPFRONT") -> dict[str, str]:
        """{territory id: price point id} the subscription is priced at today.

        Both relationships must be named in `include`: Apple returns a relationship
        with no `data` unless it was asked for, and a price read without its point
        looks like no price at all — which would re-write every territory on every
        run."""
        items, _ = await self._get_all_optional(
            f"/v1/subscriptions/{sub_id}/prices",
            params={"filter[planType]": plan_type,
                    "include": "territory,subscriptionPricePoint", "limit": 200})
        out: dict[str, str] = {}
        for pr in items:
            rels = pr.get("relationships", {})
            terr = (rels.get("territory") or {}).get("data")
            point = (rels.get("subscriptionPricePoint") or {}).get("data")
            if terr and point:
                out[terr["id"]] = point["id"]
        return out

    async def subscription_available_territories(self, sub_id: str) -> set[str]:
        """Territory ids the subscription is available in. Empty when availability
        has not been created yet (Apple 404s that sub-resource on a new product)."""
        data = (await self._get_optional(
            f"/v1/subscriptions/{sub_id}/subscriptionAvailability") or {}).get("data")
        if not data:
            return set()
        items, _ = await self._get_all_optional(
            f"/v1/subscriptionAvailabilities/{data['id']}/availableTerritories",
            params={"limit": 200})
        return {it["id"] for it in items}

    async def equalized_subscription_price_points(
            self, price_point_id: str, plan_type: str = "UPFRONT") -> dict[str, str]:
        """{territory id: price point id} — Apple's own conversion of one territory's
        price into every other territory: the same equalization table App Store
        Connect applies when you type a base-territory price in the UI."""
        items, _ = await self._get_all(
            f"/v1/subscriptionPricePoints/{price_point_id}/equalizations",
            params={"filter[planType]": plan_type, "include": "territory", "limit": 200})
        out: dict[str, str] = {}
        for pp in items:
            terr = (pp.get("relationships", {}).get("territory") or {}).get("data")
            if terr:
                out[terr["id"]] = pp["id"]
        return out

    async def sync_subscription_prices(self, sub_id: str, base_territory: str,
                                       customer_price: str,
                                       plan_type: str = "UPFRONT") -> tuple[int, int]:
        """Reconcile the subscription's prices to `customer_price`, in every
        territory it is available in. Returns (territories written, available).

        One invariant, no special cases: each available territory must be priced at
        Apple's own equalization of the base-territory amount. That covers the three
        cases the same way — never priced, priced only in the base territory (Apple
        refuses the review submission: "missing UPFRONT pricing for the following
        territories: DNK, GTM, NZL, ..."), and priced at an amount the input has
        since changed. Territories already at the right point are not rewritten, so
        a re-run of an unchanged plan writes nothing.

        A subscription price is per-territory: unlike an app or IAP price SCHEDULE
        — which carries a baseTerritory Apple equalizes from — subscriptionPrices
        has no base territory, so one POST prices exactly one territory."""
        wanted = await self.subscription_available_territories(sub_id)
        if not wanted:
            # Nothing to price against. Availability is created before pricing, so
            # this means it did not stick — say so instead of reporting "0 priced".
            raise RetriableError(
                f"subscription {sub_id} has no available territories — its "
                f"subscriptionAvailability must exist before it can be priced")
        base_point = await self.resolve_subscription_price_point_id(
            sub_id, base_territory, customer_price, plan_type)
        if not base_point:
            raise RetriableError(f"no {base_territory} {plan_type} subscription price point "
                                 f"matches amount {customer_price!r}")
        desired = await self.equalized_subscription_price_points(base_point, plan_type)
        desired.setdefault(base_territory, base_point)
        current = await self.subscription_prices(sub_id, plan_type)
        todo = sorted(t for t in wanted & desired.keys() if current.get(t) != desired[t])
        unmatched = sorted(wanted - desired.keys())
        if unmatched:
            # Apple offers no equalized point there, so the submission would still
            # be held for those territories: name them rather than let the 409 do it.
            log.warning("subscription %s: no equalized %s price point in %d territory(ies): %s",
                        sub_id, plan_type, len(unmatched), ", ".join(unmatched))
        await asyncio.gather(*(self.create_subscription_price(sub_id, desired[t], plan_type)
                               for t in todo))
        return len(todo), len(wanted)

    # ---- subscription review metadata (localizations + review screenshot) --
    # Group/product/availability/price make a subscription EXIST and be PRICED —
    # they do not make it SUBMITTABLE. Apple holds a subscription in
    # MISSING_METADATA until its group has a display name, the subscription has a
    # localization (display name + description), and it has an App Review
    # screenshot (the paywall/premium page). A MISSING_METADATA subscription
    # cannot be added to a review submission — that is the "add for review" step
    # blocking with nothing to select. `subscription_state` reads Apple's own
    # verdict so the submit preflight names the blocked product instead of
    # re-deriving the rules here.

    async def upsert_subscription_group_localization(
            self, group_id: str, locale: str, name: str) -> str:
        """The group's customer-facing display name for one locale."""
        data = await self._request(
            "GET", f"/v1/subscriptionGroups/{group_id}/subscriptionGroupLocalizations")
        for loc in data.get("data", []):
            if loc.get("attributes", {}).get("locale") == locale:
                await self.reconcile("subscriptionGroupLocalizations", loc["id"],
                                     {"name": name}, current=loc.get("attributes", {}))
                return loc["id"]
        body = {"data": {"type": "subscriptionGroupLocalizations",
            "attributes": {"name": name, "locale": locale},
            "relationships": {"subscriptionGroup": {
                "data": {"type": "subscriptionGroups", "id": group_id}}}}}
        return (await self._request("POST", "/v1/subscriptionGroupLocalizations",
                                    json=body))["data"]["id"]

    async def upsert_subscription_localization(self, sub_id: str, locale: str,
                                               name: str, description: str) -> str:
        """The subscription's display name + description for one locale. Both are
        what the customer sees on the App Store purchase sheet, and both are
        required before Apple leaves MISSING_METADATA."""
        attrs = {"name": name}
        if description:
            attrs["description"] = description
        data = await self._request(
            "GET", f"/v1/subscriptions/{sub_id}/subscriptionLocalizations")
        for loc in data.get("data", []):
            if loc.get("attributes", {}).get("locale") == locale:
                await self.reconcile("subscriptionLocalizations", loc["id"], attrs,
                                     current=loc.get("attributes", {}))
                return loc["id"]
        body = {"data": {"type": "subscriptionLocalizations",
            "attributes": {**attrs, "locale": locale},
            "relationships": {"subscription": {
                "data": {"type": "subscriptions", "id": sub_id}}}}}
        return (await self._request("POST", "/v1/subscriptionLocalizations",
                                    json=body))["data"]["id"]

    async def upload_subscription_review_screenshot(self, sub_id: str, file_path: str) -> str:
        """Upload the App Review screenshot (the app's premium/paywall page) for
        one subscription, and return only once Apple has processed it to COMPLETE.

        A subscription counts its review screenshot ONLY at assetDeliveryState
        COMPLETE — not while the asset merely exists. Apple processes uploads
        asynchronously (AWAITING_UPLOAD -> UPLOAD_COMPLETE -> COMPLETE / FAILED),
        so returning on mere existence (the old behaviour) let a 'successful'
        deploy leave the screenshot stuck below COMPLETE while the subscription
        stayed MISSING_METADATA — and the submit preflight then blamed the input,
        which was correct all along. This is the root of that loop.

        Idempotent and self-healing: a COMPLETE screenshot is kept as-is. Any
        OTHER existing asset is from a prior run — it has already had time to
        finish, so a non-COMPLETE one is stale (FAILED under 640x920, AWAITING_
        UPLOAD from a deploy that died before commit, or wedged at UPLOAD_COMPLETE)
        and is deleted and re-uploaded rather than polled forever. Deleting only
        FAILED/AWAITING_UPLOAD would leave a wedged UPLOAD_COMPLETE trapping every
        re-run. A freshly uploaded image that Apple then rejects raises, rather
        than re-uploading the same bytes in a loop."""
        data = await self._get_optional(f"/v1/subscriptions/{sub_id}/appStoreReviewScreenshot")
        existing = (data or {}).get("data")
        if existing:
            state = (existing.get("attributes", {}).get("assetDeliveryState") or {}).get("state")
            if state == "COMPLETE":
                return existing["id"]
            # Any prior-run asset that never reached COMPLETE is stale — start clean.
            await self._request(
                "DELETE", f"/v1/subscriptionAppStoreReviewScreenshots/{existing['id']}")
        sid = await self._upload_asset(
            "subscriptionAppStoreReviewScreenshots", file_path,
            {"subscription": {"data": {"type": "subscriptions", "id": sub_id}}})
        return await self._await_asset_complete(
            "subscriptionAppStoreReviewScreenshots", sid, file_path)

    async def _await_asset_complete(self, resource_type: str, asset_id: str,
                                    file_path: str) -> str:
        """Poll an uploaded asset until Apple finishes processing it. COMPLETE ->
        return its id. FAILED -> raise: the image is rejected (e.g. under 640x920),
        and re-uploading the same bytes would only fail again, so this is a halt
        for a human, not a retry. Still processing past the bound -> RetriableError
        so a resume / --wait picks it up once Apple is done."""
        for _ in range(self._asset_ready_attempts):
            data = await self._request("GET", f"/v1/{resource_type}/{asset_id}")
            state = ((data.get("data", {}).get("attributes", {})
                      .get("assetDeliveryState")) or {}).get("state")
            if state == "COMPLETE":
                return asset_id
            if state == "FAILED":
                raise AscApiError(422, f"Apple rejected review screenshot "
                    f"{os.path.basename(file_path)} (assetDeliveryState FAILED) — it must be "
                    f"a valid PNG/JPEG, min 640x920 px")
            await self._sleep(self._asset_ready_interval)
        raise RetriableError(f"review screenshot {os.path.basename(file_path)} still processing "
            f"after {self._asset_ready_attempts * self._asset_ready_interval:.0f}s — re-run deploy")

    async def subscription_state(self, sub_id: str) -> str | None:
        """MISSING_METADATA / READY_TO_SUBMIT / ... — Apple's own submittability
        verdict for the subscription."""
        data = await self._request("GET", f"/v1/subscriptions/{sub_id}")
        return data.get("data", {}).get("attributes", {}).get("state")

    async def subscription_metadata_gaps(self, sub_id: str) -> list[str]:
        """The concrete pieces Apple is still missing for a MISSING_METADATA
        subscription, read from its actual resources rather than guessed from a
        canned string. Empty when everything required is present (Apple may still
        be processing an uploaded asset for a few seconds)."""
        gaps: list[str] = []
        locs = (await self._get_optional(
            f"/v1/subscriptions/{sub_id}/subscriptionLocalizations") or {}).get("data") or []
        if not any((loc.get("attributes", {}).get("description") or "").strip() for loc in locs):
            gaps.append("a localized description")
        available = await self.subscription_available_territories(sub_id)
        if not available:
            gaps.append("territory availability")
        priced = set(await self.subscription_prices(sub_id))
        if not priced:
            gaps.append("a price")
        elif available - priced:
            # The gap that used to reach the user only as Apple's wall-of-territory
            # 409 at submit time: priced somewhere, but not everywhere it sells.
            unpriced = sorted(available - priced)
            gaps.append(f"a price in {len(unpriced)} of its {len(available)} available "
                        f"territories (e.g. {', '.join(unpriced[:5])}) — re-run deploy to "
                        f"equalize the base price into them")
        shot = (await self._get_optional(
            f"/v1/subscriptions/{sub_id}/appStoreReviewScreenshot") or {}).get("data")
        state = ((shot or {}).get("attributes", {}).get("assetDeliveryState") or {}).get("state")
        if not shot:
            gaps.append("an App Review screenshot")
        elif state != "COMPLETE":
            gaps.append(f"an App Review screenshot Apple has finished processing "
                        f"(its asset is {state or 'in an unknown state'}, not COMPLETE)")
        return gaps

    # ---- app screenshots (reserve -> upload -> commit) --------------------
    # Apple's asset upload is a 3-step dance, verified live: reserve an appScreenshot
    # (returns uploadOperations with pre-signed URLs), PUT the bytes to each, then
    # PATCH uploaded=true + the MD5 so Apple can verify the transfer. Screenshots
    # live in an appScreenshotSet keyed by (version localization, display type).

    async def find_or_create_screenshot_set(self, loc_id: str, display_type: str) -> str:
        data = await self._request(
            "GET", f"/v1/appStoreVersionLocalizations/{loc_id}/appScreenshotSets")
        for s in data.get("data", []):
            if s.get("attributes", {}).get("screenshotDisplayType") == display_type:
                return s["id"]
        body = {"data": {"type": "appScreenshotSets",
            "attributes": {"screenshotDisplayType": display_type},
            "relationships": {"appStoreVersionLocalization": {
                "data": {"type": "appStoreVersionLocalizations", "id": loc_id}}}}}
        return (await self._request("POST", "/v1/appScreenshotSets", json=body))["data"]["id"]

    async def screenshot_set_count(self, set_id: str) -> int:
        data = await self._request("GET", f"/v1/appScreenshotSets/{set_id}/appScreenshots")
        return len(data.get("data", []))

    async def clear_failed_screenshots(self, set_id: str) -> int:
        """Delete any screenshot in `set_id` whose asset processing FAILED (e.g.
        wrong pixel dimensions) so a resume re-uploads instead of skipping
        forever — screenshot_set_count() counts FAILED entries too, and nothing
        else in this pipeline ever removes a dead upload. Returns the number
        deleted."""
        data = await self._request("GET", f"/v1/appScreenshotSets/{set_id}/appScreenshots")
        failed = [s["id"] for s in data.get("data", [])
                  if s.get("attributes", {}).get("assetDeliveryState", {}).get("state") == "FAILED"]
        for sid in failed:
            await self._request("DELETE", f"/v1/appScreenshots/{sid}")
        return len(failed)

    async def _upload_asset(self, resource_type: str, file_path: str,
                            relationships: dict) -> str:
        """Reserve, upload, and commit one asset. Returns its id. Apple's asset
        dance is identical for every asset type (appScreenshots,
        subscriptionAppStoreReviewScreenshots, ...) — only the resource name and
        the owning relationship differ. The PUTs go to Apple's pre-signed asset
        URLs (absolute — not the ASC base), so they use a bare client. Raises
        AscApiError on any failed transfer."""
        raw = open(file_path, "rb").read()
        checksum = hashlib.md5(raw).hexdigest()
        reserve = {"data": {"type": resource_type,
            "attributes": {"fileName": os.path.basename(file_path), "fileSize": len(raw)},
            "relationships": relationships}}
        resp = await self._request("POST", f"/v1/{resource_type}", json=reserve)
        sid = resp["data"]["id"]
        ops = resp["data"]["attributes"].get("uploadOperations") or []
        async with httpx.AsyncClient(timeout=180.0) as up:
            for op in ops:
                headers = {x["name"]: x["value"] for x in op.get("requestHeaders", [])}
                chunk = raw[op["offset"]:op["offset"] + op["length"]]
                r = await up.request(op["method"], op["url"], headers=headers, content=chunk)
                if r.status_code >= 400:
                    raise AscApiError(r.status_code, f"{resource_type} PUT failed: {r.text[:200]}")
        commit = {"data": {"type": resource_type, "id": sid,
            "attributes": {"uploaded": True, "sourceFileChecksum": checksum}}}
        await self._request("PATCH", f"/v1/{resource_type}/{sid}", json=commit)
        return sid

    async def upload_screenshot(self, set_id: str, file_path: str) -> str:
        return await self._upload_asset("appScreenshots", file_path,
            {"appScreenshotSet": {"data": {"type": "appScreenshotSets", "id": set_id}}})

    # ---- build selection --------------------------------------------------
    # Uploading a binary is out of scope (Xcode/Transporter only). But a version
    # cannot join a review submission until a *processed* build is attached to it
    # — the "Build" section in App Store Connect. Skipping this is what makes the
    # reviewSubmissionItems POST 409 with "the build associated with
    # appStoreVersions ... was not found". Selecting an already-uploaded build is
    # a metadata relationship (PATCH .../relationships/build), so we do it here.

    async def version_build_id(self, version_id: str) -> str | None:
        """The build currently attached to the version, or None. Apple 404s the
        relationship read when nothing is attached yet (treated as None)."""
        data = await self._get_optional(f"/v1/appStoreVersions/{version_id}/build")
        return ((data or {}).get("data") or {}).get("id")

    async def latest_valid_build(self, app_id: str, version_string: str) -> str | None:
        """The most recently uploaded non-expired, fully-processed (VALID) build
        whose pre-release version matches `version_string`, or None when the
        binary has not been uploaded/processed yet. A version can carry several
        build numbers under one marketing version; absent an explicit build
        number we select the newest, matching what a human picks in the UI."""
        data = await self._request("GET", "/v1/builds", params={
            "filter[app]": app_id,
            "filter[preReleaseVersion.version]": version_string,
            "filter[processingState]": "VALID",
            "filter[expired]": "false",
            "sort": "-uploadedDate",
            "limit": "1",
        })
        builds = data.get("data", [])
        return builds[0]["id"] if builds else None

    async def newest_build(self, app_id: str, version_string: str) -> dict | None:
        """The most recently uploaded non-expired build for `version_string`
        regardless of processing state, as {"id", "state"} where state is Apple's
        processingState (PROCESSING / VALID / FAILED / INVALID), or None when
        nothing was uploaded. This is what lets the submit preflight report *why*
        a build can't be attached — never uploaded vs still processing vs failed —
        instead of the bare 'build not found' Apple 409s with. (fastlane's
        select_build waits on this same processing state before selecting.)"""
        data = await self._request("GET", "/v1/builds", params={
            "filter[app]": app_id,
            "filter[preReleaseVersion.version]": version_string,
            "filter[expired]": "false",
            "sort": "-uploadedDate",
            "limit": "1",
        })
        builds = data.get("data", [])
        if not builds:
            return None
        b = builds[0]
        return {"id": b["id"], "state": b.get("attributes", {}).get("processingState")}

    async def attach_build(self, version_id: str, build_id: str) -> None:
        """Point the version's to-one build relationship at `build_id` (204 No
        Content). Idempotent: re-PATCHing the same build is a no-op for Apple."""
        await self._request(
            "PATCH", f"/v1/appStoreVersions/{version_id}/relationships/build",
            json={"data": {"type": "builds", "id": build_id}})

    async def ensure_build_selected(self, app_id: str, version_id: str,
                                    version_string: str) -> str | None:
        """Guarantee the version has a build attached, selecting the latest VALID
        one when it does not. Returns the attached build id, or None when no VALID
        build exists to attach (binary not uploaded, or still processing)."""
        current = await self.version_build_id(version_id)
        if current:
            return current
        build_id = await self.latest_valid_build(app_id, version_string)
        if build_id:
            await self.attach_build(version_id, build_id)
        return build_id

    async def ensure_build_encryption(self, build_id: str, uses_non_exempt: bool) -> bool:
        """Declare the build's export compliance (usesNonExemptEncryption) when
        Apple doesn't already have it. Without it — and without an
        ITSAppUsesNonExemptEncryption key in the build's Info.plist — the review
        submission 409s "You must provide a value for the attribute
        'usesNonExemptEncryption'". Idempotent: Apple locks the value once
        declared, so an existing (non-None) value is left untouched. Returns True
        if this call set it."""
        data = await self._request("GET", f"/v1/builds/{build_id}")
        if data.get("data", {}).get("attributes", {}).get("usesNonExemptEncryption") is not None:
            return False
        await self._request("PATCH", f"/v1/builds/{build_id}", json={"data": {
            "type": "builds", "id": build_id,
            "attributes": {"usesNonExemptEncryption": uses_non_exempt},
        }})
        return True

    # ---- review submission (behind the manual gate) -----------------------

    # A submission in any of these states blocks creating another one for the
    # same platform; READY_FOR_REVIEW is an unsubmitted draft we can reuse.
    OPEN_SUBMISSION_STATES = frozenset({
        "READY_FOR_REVIEW", "WAITING_FOR_REVIEW", "IN_REVIEW", "UNRESOLVED_ISSUES",
    })

    # A product version in one of these has NOT been submitted yet: Apple accepts it
    # onto a review submission from PREPARE_FOR_SUBMISSION or DEVELOPER_REJECTED
    # ("Only versions in 'Prepare for Submission' or 'Developer Rejected' state can
    # be submitted" — its own words), and READY_FOR_REVIEW means it is already
    # sitting on one, ours or a stray (see _release_items_held_elsewhere). The
    # PRODUCT's own state is never the signal: a subscription stays MISSING_METADATA
    # until its first version is submitted with an app version. subscriptionVersion,
    # subscriptionGroupVersion and inAppPurchaseVersion share one state enum
    # (verified in resources/openapi/latest.json), so one set covers all three.
    PRODUCT_VERSION_SUBMITTABLE = frozenset({
        "PREPARE_FOR_SUBMISSION", "DEVELOPER_REJECTED", "READY_FOR_REVIEW"})

    async def _current_version(self, path: str) -> tuple[str, str] | None:
        """(version id, state) for a product's current version, or None if it has
        none. Prefers a version Apple would still accept onto a submission over
        whatever the list happens to return first — list order is not documented."""
        items, _ = await self._get_all_optional(path)
        if not items:
            return None
        chosen = next((v for v in items
                       if v.get("attributes", {}).get("state") in self.PRODUCT_VERSION_SUBMITTABLE),
                      items[0])
        return chosen["id"], chosen.get("attributes", {}).get("state")

    async def subscription_current_version(self, sub_id: str) -> tuple[str, str] | None:
        """The subscriptionVersion Apple submits WITH the app version — the
        submittable unit; the subscription's own `state` is not."""
        return await self._current_version(f"/v1/subscriptions/{sub_id}/versions")

    async def in_app_purchase_current_version(self, iap_id: str) -> tuple[str, str] | None:
        """The inAppPurchaseVersion Apple submits WITH the app version. Same rule as
        a subscription: a first IAP cannot be reviewed on its own."""
        return await self._current_version(f"/v2/inAppPurchases/{iap_id}/versions")

    async def subscription_group_current_version(self, group_id: str) -> tuple[str, str] | None:
        """(subscriptionGroupVersion id, state) for the group's current version, or
        None if it has none. Apple treats the GROUP's first version as its own
        review item: submitting a subscription without it is refused with
        "SubscriptionVersion <id> must be submitted with its subscription group
        version when the group has no approved version"."""
        return await self._current_version(f"/v1/subscriptionGroups/{group_id}/versions")

    # (relationship, resource-type) for each kind of item a submission can carry.
    # The app version, plus the product versions Apple requires to be submitted
    # WITH it — a first auto-renewable subscription (and a first IAP) cannot be
    # submitted on its own; it rides the app version's review submission.
    _ITEM_RELS = ("appStoreVersion", "subscriptionVersion", "inAppPurchaseVersion",
                  "subscriptionGroupVersion")

    async def create_review_submission(self, app_id: str, platform: str, version_id: str,
                                       product_versions: "list[tuple[str, str, str]]" = ()) -> str:
        """Find-or-create the open review submission, attach the app version AND
        every product version (subscription / IAP) as its own item, then submit.
        `product_versions` is (relationship, resource_type, version_id) tuples,
        e.g. ("subscriptionVersion", "subscriptionVersions", "v123"). Each step is
        skipped when already done, so a run that died between steps resumes instead
        of colliding with its own leftover draft."""
        wanted = [("appStoreVersion", "appStoreVersions", version_id), *product_versions]
        subs, _ = await self._get_all(f"/v1/apps/{app_id}/reviewSubmissions")
        open_sub = next((s for s in subs
                         if s.get("attributes", {}).get("platform") == platform
                         and s.get("attributes", {}).get("state") in self.OPEN_SUBMISSION_STATES),
                        None)
        if open_sub:
            submission_id = open_sub["id"]
            state = open_sub["attributes"]["state"]
            # `include` is not optional here: without it Apple returns the items
            # with NO relationships block at all (verified live), so every item read
            # back as "attached to nothing", nothing was ever recognised as already
            # added, and the retry POSTed a duplicate — 409 "appStoreVersion <id>
            # was already added to this reviewSubmission", which is what turned one
            # failed submit into a submission that could never be resumed.
            items, _ = await self._get_all(
                f"/v1/reviewSubmissions/{submission_id}/items",
                params={"include": ",".join(self._ITEM_RELS), "limit": 200})
            attached = {
                (rel, ((it.get("relationships", {}).get(rel) or {}).get("data") or {}).get("id"))
                for it in items
                for rel in self._ITEM_RELS
                if ((it.get("relationships", {}).get(rel) or {}).get("data") or {}).get("id")
            }
        else:
            sub = await self._request("POST", "/v1/reviewSubmissions", json={"data": {
                "type": "reviewSubmissions",
                "attributes": {"platform": platform},
                "relationships": {"app": {"data": {"type": "apps", "id": app_id}}},
            }})
            submission_id, state, attached = sub["data"]["id"], "READY_FOR_REVIEW", set()
        if state != "READY_FOR_REVIEW":
            # In flight (WAITING_FOR_REVIEW / IN_REVIEW / UNRESOLVED_ISSUES) — items
            # can no longer be added. Containing our version: already submitted,
            # idempotent success. Otherwise Apple won't accept a second submission.
            if ("appStoreVersion", version_id) in attached:
                return submission_id
            raise AscApiError(409, (
                f"review submission {submission_id} is {state} for {platform} and does "
                f"not contain version {version_id}; Apple allows one submission at a "
                f"time — wait for it to finish or cancel it in App Store Connect"))
        missing = [(rel, rtype, rid) for (rel, rtype, rid) in wanted
                   if (rel, rid) not in attached]
        if missing:
            await self._release_items_held_elsewhere(submission_id, subs, missing)
        for rel, rtype, rid in missing:
            await self._request("POST", "/v1/reviewSubmissionItems", json={"data": {
                "type": "reviewSubmissionItems",
                "relationships": {
                    "reviewSubmission": {"data": {"type": "reviewSubmissions", "id": submission_id}},
                    rel: {"data": {"type": rtype, "id": rid}},
                },
            }})
        if missing:
            # Adding items is asynchronous on Apple's side: the version settles into
            # READY_FOR_REVIEW a beat later, and submitting before it does races into
            # a 409. fastlane's submit_for_review waits out exactly this window
            # (deliver/submit_for_review.rb) before submitting; mirror it.
            await self._await_review_ready(version_id)
        # A reviewSubmission is a draft until this PATCH — without it the
        # version never reaches App Review and --wait polls forever.
        await self._request("PATCH", f"/v1/reviewSubmissions/{submission_id}", json={"data": {
            "type": "reviewSubmissions", "id": submission_id,
            "attributes": {"submitted": True},
        }})
        return submission_id

    async def _release_items_held_elsewhere(self, keep_id: str, submissions: list,
                                            wanted: list) -> None:
        """Detach what we are about to submit from any OTHER open, never-submitted
        review submission of this app.

        Apple parks a resource that needs review in a submission of its own: adding
        a subscriptionVersion to ours makes it create a platform-less draft holding
        the subscription GROUP version. A resource sitting in one submission cannot
        be added to another — "Subscription group version <id> cannot be submitted
        for review in its current state. Only versions in 'Prepare for Submission'
        or 'Developer Rejected' state can be submitted" — while Apple simultaneously
        refuses the submit because the group version is not in ours. Removing the
        stray item returns it to PREPARE_FOR_SUBMISSION, breaking that deadlock.

        A submission Apple already has (submittedDate set) is never touched."""
        targets = {(rel, rid) for rel, _rtype, rid in wanted}
        for s in submissions:
            attrs = s.get("attributes", {})
            if (s["id"] == keep_id or attrs.get("submittedDate")
                    or attrs.get("state") not in self.OPEN_SUBMISSION_STATES):
                continue
            items, _ = await self._get_all(
                f"/v1/reviewSubmissions/{s['id']}/items",
                params={"include": ",".join(self._ITEM_RELS), "limit": 200})
            for it in items:
                for rel in self._ITEM_RELS:
                    rid = ((it.get("relationships", {}).get(rel) or {}).get("data") or {}).get("id")
                    if rid and (rel, rid) in targets:
                        log.warning("review submission %s is holding %s %s — releasing it so it "
                                    "can be submitted with the app version", s["id"], rel, rid)
                        await self._request("DELETE", f"/v1/reviewSubmissionItems/{it['id']}")

    # The state a version reaches once its review-submission item is accepted and
    # it is ready to be submitted — fastlane polls for exactly this.
    REVIEW_READY_STATE = "READY_FOR_REVIEW"

    async def _await_review_ready(self, version_id: str) -> str | None:
        """Poll appVersionState until READY_FOR_REVIEW, mirroring fastlane's
        10 x 15s loop. Returns the state seen; on exhaustion it returns the last
        (non-ready) state and lets the caller submit anyway, so a version that
        never settles surfaces Apple's real, specific error on the submit PATCH
        rather than being silently blocked here."""
        state = None
        for attempt in range(self._review_ready_attempts):
            state = await self.app_version_state(version_id)
            if state == self.REVIEW_READY_STATE:
                return state
            if attempt < self._review_ready_attempts - 1:
                await self._sleep(self._review_ready_interval)
        return state
