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
                 backoff_seconds: float = 1.0, backoff_cap_seconds: float = 60.0,
                 server_error_delay: float = 3.0, sleep=asyncio.sleep,
                 review_ready_attempts: int = 10, review_ready_interval: float = 15.0):
        self._tp = token_provider
        self._http = httpx.AsyncClient(base_url=base_url, transport=transport, timeout=30.0)
        # Cap in-flight requests. Locale pushes fan out per locale (see
        # handlers.push_api_handler), so without this a many-locale app fires every
        # request at once and manufactures the 429s handled below. deliver caps the
        # same fan-out at 10 threads (fastlane_core/queue_worker.rb).
        self._sem = asyncio.Semaphore(max_concurrency)
        self._max_retries = max_retries
        self._backoff = backoff_seconds
        self._backoff_cap = backoff_cap_seconds
        self._server_error_delay = server_error_delay
        self._sleep = sleep  # injectable so retry tests run without real waiting
        # fastlane's submit_for_review polls the version into READY_FOR_REVIEW
        # after adding the item and before submitting; these mirror its 10 x 15s.
        self._review_ready_attempts = review_ready_attempts
        self._review_ready_interval = review_ready_interval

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
        last: AscApiError | None = None
        for _ in range(self._max_retries):
            # Sleeps below happen outside the semaphore so a backing-off request
            # never holds a slot another request could use.
            async with self._sem:
                r = await self._http.request(method, path, headers=self._headers(),
                                             json=json, params=params)
            if r.status_code == 429:
                last = AscApiError(429, "rate limited")
                retry_after = _retry_after_seconds(r.headers.get("Retry-After"))
                await self._sleep(delay if retry_after is None else retry_after)
                delay = min(delay * 2, self._backoff_cap)
                continue
            if r.status_code in SERVER_ERROR_STATUSES:
                last = AscApiError(r.status_code, r.text)
                await self._sleep(self._server_error_delay)
                continue
            if r.status_code >= 400:
                # 4xx: deterministic. AscApiError carries retriable=False, so the
                # phase runner halts cleanly on the first hit instead of retrying a
                # request that will get the identical answer.
                raise AscApiError(r.status_code, r.text)
            return r.json() if r.content else {}
        raise last  # type: ignore[misc]  # unreachable with max_retries >= 1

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
        items, included = await self._get_all_optional(
            f"/v1/appPriceSchedules/{sid}/manualPrices",
            params={"include": "appPricePoint",
                    "fields[appPricePoints]": "customerPrice,territory", "limit": 200},
        )
        by_id = {i["id"]: i for i in included}
        for p in items:
            pid = p.get("relationships", {}).get("appPricePoint", {}).get("data", {}).get("id")
            point = by_id.get(pid, {})
            terr = point.get("relationships", {}).get("territory", {}).get("data", {}).get("id")
            if terr == base_territory:
                return point.get("attributes", {}).get("customerPrice")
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

    async def subscription_has_price(self, sub_id: str) -> bool:
        """Whether the subscription already has any price set (idempotency guard)."""
        data = await self._get_optional(f"/v1/subscriptions/{sub_id}/prices")
        return bool(data and data.get("data"))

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
        one subscription. Idempotent: the relationship is to-ONE, so an existing
        screenshot is kept — unless its asset processing FAILED (e.g. under
        Apple's 640x920 minimum), in which case it is deleted and re-uploaded, or
        the subscription would sit MISSING_METADATA forever with a dead asset."""
        data = await self._get_optional(f"/v1/subscriptions/{sub_id}/appStoreReviewScreenshot")
        existing = (data or {}).get("data")
        if existing:
            state = (existing.get("attributes", {}).get("assetDeliveryState") or {}).get("state")
            if state != "FAILED":
                return existing["id"]
            await self._request(
                "DELETE", f"/v1/subscriptionAppStoreReviewScreenshots/{existing['id']}")
        return await self._upload_asset(
            "subscriptionAppStoreReviewScreenshots", file_path,
            {"subscription": {"data": {"type": "subscriptions", "id": sub_id}}})

    async def subscription_state(self, sub_id: str) -> str | None:
        """MISSING_METADATA / READY_TO_SUBMIT / ... — Apple's own submittability
        verdict for the subscription."""
        data = await self._request("GET", f"/v1/subscriptions/{sub_id}")
        return data.get("data", {}).get("attributes", {}).get("state")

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

    # ---- review submission (behind the manual gate) -----------------------

    # A submission in any of these states blocks creating another one for the
    # same platform; READY_FOR_REVIEW is an unsubmitted draft we can reuse.
    OPEN_SUBMISSION_STATES = frozenset({
        "READY_FOR_REVIEW", "WAITING_FOR_REVIEW", "IN_REVIEW", "UNRESOLVED_ISSUES",
    })

    async def create_review_submission(self, app_id: str, platform: str, version_id: str) -> str:
        """Find-or-create the open review submission, attach the version if it
        isn't an item yet, and submit. Each step is skipped when already done,
        so a run that died between steps (e.g. the item POST 409ing on an
        unsubmittable version) resumes instead of colliding with its own
        leftover draft."""
        subs, _ = await self._get_all(f"/v1/apps/{app_id}/reviewSubmissions")
        open_sub = next((s for s in subs
                         if s.get("attributes", {}).get("platform") == platform
                         and s.get("attributes", {}).get("state") in self.OPEN_SUBMISSION_STATES),
                        None)
        if open_sub:
            submission_id = open_sub["id"]
            state = open_sub["attributes"]["state"]
            items = await self._request(
                "GET", f"/v1/reviewSubmissions/{submission_id}/items",
                params={"include": "appStoreVersion"})
            attached = any(
                ((it.get("relationships", {}).get("appStoreVersion") or {})
                 .get("data") or {}).get("id") == version_id
                for it in items.get("data", []))
        else:
            sub = await self._request("POST", "/v1/reviewSubmissions", json={"data": {
                "type": "reviewSubmissions",
                "attributes": {"platform": platform},
                "relationships": {"app": {"data": {"type": "apps", "id": app_id}}},
            }})
            submission_id, state, attached = sub["data"]["id"], "READY_FOR_REVIEW", False
        if state != "READY_FOR_REVIEW":
            # In flight (WAITING_FOR_REVIEW / IN_REVIEW / UNRESOLVED_ISSUES).
            # Containing our version: already submitted, idempotent success.
            # Otherwise Apple won't accept a second submission — say so instead
            # of returning a submission this version is not part of.
            if attached:
                return submission_id
            raise AscApiError(409, (
                f"review submission {submission_id} is {state} for {platform} and does "
                f"not contain version {version_id}; Apple allows one submission at a "
                f"time — wait for it to finish or cancel it in App Store Connect"))
        if not attached:
            await self._request("POST", "/v1/reviewSubmissionItems", json={"data": {
                "type": "reviewSubmissionItems",
                "relationships": {
                    "reviewSubmission": {"data": {"type": "reviewSubmissions", "id": submission_id}},
                    "appStoreVersion": {"data": {"type": "appStoreVersions", "id": version_id}},
                },
            }})
            # Adding the item is asynchronous on Apple's side: the version settles
            # into READY_FOR_REVIEW a beat later, and submitting before it does
            # races into a 409. fastlane's submit_for_review waits out exactly this
            # window (deliver/submit_for_review.rb) before submitting; mirror it.
            await self._await_review_ready(version_id)
        # A reviewSubmission is a draft until this PATCH — without it the
        # version never reaches App Review and --wait polls forever.
        await self._request("PATCH", f"/v1/reviewSubmissions/{submission_id}", json={"data": {
            "type": "reviewSubmissions", "id": submission_id,
            "attributes": {"submitted": True},
        }})
        return submission_id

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
