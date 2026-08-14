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
    return {
        "data": {
            "type": "apps",
            "attributes": {
                "sku": sku,
                "primaryLocale": primary_locale,
                "bundleId": bundle_id,
                "companyName": company_name,
            },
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
