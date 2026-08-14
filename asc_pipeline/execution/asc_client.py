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
import datetime as _dt
from decimal import Decimal, InvalidOperation

import httpx

from ..halt import RetriableError
from .auth.jwt_token import TokenProvider

PROD_BASE = "https://api.appstoreconnect.apple.com"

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


class AscApiError(RetriableError):
    def __init__(self, status: int, body: str):
        super().__init__(f"ASC API {status}: {body[:200]}")
        self.status = status


class AscClient:
    def __init__(self, token_provider: TokenProvider, base_url: str = PROD_BASE,
                 transport: httpx.BaseTransport | None = None,
                 max_concurrency: int = 10, max_retries: int = 5,
                 backoff_seconds: float = 1.0, backoff_cap_seconds: float = 60.0,
                 server_error_delay: float = 3.0, sleep=asyncio.sleep):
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
                raise AscApiError(r.status_code, r.text)  # 4xx: our bug, retrying won't help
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
            return "skipped"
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
        it server-side). startDate defaults to today (effective now)."""
        price_id = "${local-manual-price-1}"
        body = {
            "data": {
                "type": "appPriceSchedules",
                "relationships": {
                    "app": {"data": {"type": "apps", "id": app_id}},
                    "baseTerritory": {"data": {"type": "territories", "id": base_territory}},
                    "manualPrices": {"data": [{"type": "appPrices", "id": price_id}]},
                },
            },
            "included": [{
                "type": "appPrices",
                "id": price_id,
                "attributes": {"startDate": start_date
                               or _dt.datetime.now(tz=_dt.timezone.utc).date().isoformat()},
                "relationships": {"appPricePoint": {
                    "data": {"type": "appPricePoints", "id": price_point_id}}},
            }],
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

    # ---- review submission (behind the manual gate) -----------------------

    async def create_review_submission(self, app_id: str, platform: str, version_id: str) -> str:
        sub = await self._request("POST", "/v1/reviewSubmissions", json={"data": {
            "type": "reviewSubmissions",
            "attributes": {"platform": platform},
            "relationships": {"app": {"data": {"type": "apps", "id": app_id}}},
        }})
        submission_id = sub["data"]["id"]
        await self._request("POST", "/v1/reviewSubmissionItems", json={"data": {
            "type": "reviewSubmissionItems",
            "relationships": {
                "reviewSubmission": {"data": {"type": "reviewSubmissions", "id": submission_id}},
                "appStoreVersion": {"data": {"type": "appStoreVersions", "id": version_id}},
            },
        }})
        return submission_id
