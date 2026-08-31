"""Iris private-API client — the ONE App Store Connect operation the public REST
API cannot do: creating an app record.

The vendored OpenAPI spec (resources/openapi/latest.json, 4.4.1) declares only GET
on `/v1/apps` and GET+PATCH on `/v1/apps/{id}` — there is no app-create request
schema at all, so `POST /v1/apps` returns 403 FORBIDDEN_ERROR. App creation only
exists on Apple's Iris backend (the one the ASC web app itself calls), which is
cookie-authenticated rather than JWT-authenticated.

The endpoint, the five required headers, and the compound JSON:API body below are
ported byte-for-byte from tddworks/asc-cli (MIT), verified against its
`IrisClient.swift`, `IrisCreateAppDocument.swift`, and
`IrisSDKAppBundleRepository.swift`. Nothing here is guessed.

Prerequisite: `bundleId` must already be a registered bundle ID in the account
(POST /v1/bundleIds — public REST) before this call; the ASC "New App" dialog only
offers registered ids and the Iris backend validates against them.
"""

from __future__ import annotations

import httpx

IRIS_BASE = "https://appstoreconnect.apple.com/iris/v1"
_JSON_API = "application/vnd.api+json"
# Chrome UA string exactly as asc-cli sends it; Apple's Iris backend rejects the
# call as non-browser without a realistic user-agent.
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)


class IrisApiError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"iris API {status}: {body[:300]}")
        self.status = status
        self.body = body          # full JSON:API error body, for extracting `detail`

    def detail(self) -> str | None:
        """Apple's human-readable `detail` for the first error, if present. The
        JSON:API `code`/`title` are generic (e.g. DUPLICATE.DIFFERENT_ACCOUNT);
        the `detail` is the specific cause ('The App Name you entered is already
        being used.'), which is what a human actually needs."""
        import json as _json
        try:
            errors = _json.loads(self.body).get("errors", [])
            if errors:
                d = errors[0].get("detail") or errors[0].get("title")
                ptr = errors[0].get("source", {}).get("pointer")
                if d and ptr:
                    return f"{d} (field: {ptr})"
                return d
        except (ValueError, KeyError, AttributeError, TypeError):
            pass
        return None


def build_app_create_document(
    *,
    name: str,
    bundle_id: str,
    sku: str,
    primary_locale: str,
    platforms: list[str],
    version_string: str,
    company_name: str | None = None,
) -> dict:
    """The compound JSON:API document Iris expects for `POST /iris/v1/apps`.

    `bundleId` rides as a plain string ATTRIBUTE (not a relationship linkage like
    the public /v1/bundleIds resource). The app name lives in an included
    appInfoLocalizations resource, wired to the app by client-minted `${...}`
    placeholder ids that Apple resolves server-side — the same local-id pattern
    asc_client.py already uses for appPriceSchedules and appAvailabilities. One
    appStoreVersions block is emitted per platform.
    """
    app_info_id = "${new-appInfo-id}"
    app_info_loc_id = "${new-appInfoLocalization-id}"
    version_refs: list[dict] = []
    included: list[dict] = []
    for platform in platforms:
        p = platform.lower()
        version_id = f"${{store-version-{p}}}"
        version_loc_id = f"${{new-{p}VersionLocalization-id}}"
        version_refs.append({"type": "appStoreVersions", "id": version_id})
        included.append({
            "type": "appStoreVersions",
            "id": version_id,
            "attributes": {"platform": platform, "versionString": version_string},
            "relationships": {"appStoreVersionLocalizations": {
                "data": [{"type": "appStoreVersionLocalizations", "id": version_loc_id}]}},
        })
        included.append({
            "type": "appStoreVersionLocalizations",
            "id": version_loc_id,
            "attributes": {"locale": primary_locale},
        })
    included.append({
        "type": "appInfos",
        "id": app_info_id,
        "relationships": {"appInfoLocalizations": {
            "data": [{"type": "appInfoLocalizations", "id": app_info_loc_id}]}},
    })
    included.append({
        "type": "appInfoLocalizations",
        "id": app_info_loc_id,
        "attributes": {"locale": primary_locale, "name": name},
    })
    attributes = {
        "sku": sku,
        "primaryLocale": primary_locale,
        "bundleId": bundle_id,
    }
    # companyName is OMITTED when absent, never sent as null: Apple's Iris backend
    # 500s on an explicit `"companyName": null`, and the production create path
    # (app_provision.ensure_app) does not supply one, so the key must drop out
    # entirely rather than serialize a None.
    if company_name:
        attributes["companyName"] = company_name
    return {
        "data": {
            "type": "apps",
            "attributes": attributes,
            "relationships": {
                "appStoreVersions": {"data": version_refs},
                "appInfos": {"data": [{"type": "appInfos", "id": app_info_id}]},
            },
        },
        "included": included,
    }


class IrisClient:
    """Cookie-authenticated client for the Iris backend. `cookie_header` is the
    full `Cookie:` string (myacinfo, itctx, dqsid, ...) from an authenticated
    session — see SessionAuth.cookie_header(). Transport is injectable for tests."""

    def __init__(self, cookie_header: str, *, base_url: str = IRIS_BASE,
                 transport: httpx.BaseTransport | None = None):
        self._cookie = cookie_header
        self._http = httpx.AsyncClient(base_url=base_url, transport=transport, timeout=30.0)

    async def aclose(self) -> None:
        await self._http.aclose()

    def _headers(self) -> dict[str, str]:
        return {
            "accept": _JSON_API,
            "content-type": _JSON_API,
            "cookie": self._cookie,
            "user-agent": _USER_AGENT,
            "x-csrf-itc": "[asc-ui]",
        }

    async def create_app(
        self,
        *,
        name: str,
        bundle_id: str,
        sku: str,
        primary_locale: str,
        platforms: list[str],
        version_string: str,
        company_name: str | None = None,
    ) -> str:
        """POST the app record and return its new resource id. Callers must guard
        this with a REST find-by-bundle first — bundle ids are globally unique, so
        a blind re-POST for an existing app 409s."""
        body = build_app_create_document(
            name=name, bundle_id=bundle_id, sku=sku, primary_locale=primary_locale,
            platforms=platforms, version_string=version_string, company_name=company_name)
        r = await self._http.post("/apps", headers=self._headers(), json=body)
        if r.status_code >= 400:
            raise IrisApiError(r.status_code, r.text)
        return r.json()["data"]["id"]

    # ---- App Privacy (data usages) ----------------------------------------
    # There is NO public REST endpoint for App Privacy (the vendored 4.4.1 spec has
    # none; GET /v1/apps/{id}/appDataUsages 404s "relationship does not exist"), so
    # the nutrition label is set here on Iris. Endpoints + JSON:API shapes are ported
    # from fastlane's spaceship (tunes.rb / upload_app_privacy_details_to_app_store):
    #   GET    /apps/{id}/dataUsages                 -> existing records (paged)
    #   DELETE /appDataUsages/{id}                   -> remove one
    #   POST   /appDataUsages                        -> app + category + purpose + dataProtection
    #   GET    /apps/{id}/dataUsagePublishState      -> {id, published}
    #   PATCH  /appDataUsagesPublishState/{id}       -> {published: true}

    async def _iris(self, method: str, path: str, *, json: dict | None = None,
                    params: dict | None = None) -> dict:
        r = await self._http.request(method, path, headers=self._headers(),
                                     json=json, params=params)
        if r.status_code >= 400:
            raise IrisApiError(r.status_code, r.text)
        return r.json() if r.content else {}

    async def list_data_usages(
            self, app_id: str) -> list[tuple[str, tuple[str | None, str | None, str | None]]]:
        """(record_id, (category, purpose, dataProtection)) for every existing
        appDataUsage, following pagination. The token ids double as relationship
        ids, so the triple is read straight from the relationship linkage;
        `include` forces that linkage into the response (same includes fastlane's
        spaceship requests). Absent relationships (e.g. a not-collected record
        has no category/purpose) come back as None."""
        out: list[tuple[str, tuple[str | None, str | None, str | None]]] = []
        path: str | None = f"/apps/{app_id}/dataUsages"
        params: dict | None = {"limit": 200, "include": "category,purpose,dataProtection"}
        while path:
            data = await self._iris("GET", path, params=params)
            for d in data.get("data", []):
                rels = d.get("relationships", {})
                cat, pur, prot = ((rels.get(k, {}).get("data") or {}).get("id")
                                  for k in ("category", "purpose", "dataProtection"))
                out.append((d["id"], (cat, pur, prot)))
            path = data.get("links", {}).get("next")
            params = None  # `next` is an absolute URL carrying its own query
        return out

    async def delete_data_usage(self, usage_id: str) -> None:
        await self._iris("DELETE", f"/appDataUsages/{usage_id}")

    async def create_data_usage(self, app_id: str, category_id: str | None,
                                purpose_id: str | None, protection_id: str | None) -> str:
        """POST one appDataUsage. Only the non-None relationships are sent (a
        not-collected record has just dataProtection; a purpose/protection record
        carries category too)."""
        rels: dict = {"app": {"data": {"type": "apps", "id": app_id}}}
        if category_id:
            rels["category"] = {"data": {"type": "appDataUsageCategories", "id": category_id}}
        if purpose_id:
            rels["purpose"] = {"data": {"type": "appDataUsagePurposes", "id": purpose_id}}
        if protection_id:
            rels["dataProtection"] = {"data": {"type": "appDataUsageDataProtections", "id": protection_id}}
        body = {"data": {"type": "appDataUsages", "relationships": rels}}
        data = await self._iris("POST", "/appDataUsages", json=body)
        return data["data"]["id"]

    async def data_usage_publish_state(self, app_id: str) -> tuple[str, bool]:
        """(publish_state_id, published) for the app's privacy publish state."""
        data = await self._iris("GET", f"/apps/{app_id}/dataUsagePublishState")
        d = data["data"]
        return d["id"], bool(d.get("attributes", {}).get("published"))

    async def set_data_usage_published(self, publish_state_id: str,
                                       published: bool = True) -> None:
        body = {"data": {"type": "appDataUsagesPublishState", "id": publish_state_id,
                         "attributes": {"published": published}}}
        await self._iris("PATCH", f"/appDataUsagesPublishState/{publish_state_id}", json=body)
