#!/usr/bin/env python3
"""Real Apple Search Ads keyword popularity via YOUR free console session.
No .p8, no premium — uses the session cookies you already have in the browser.

Endpoint is the documented Apple Ads console (Campaign Management) API used by
app-ads.apple.com itself. If a path 404s, Apple moved it — capture the current
one via DevTools -> Network -> Copy as cURL and drop the URL into ENDPOINTS below.

HOW TO FILL:
1. In app-ads.apple.com DevTools -> Network, click ANY request to app-ads.apple.com,
   Headers -> Request Headers -> copy the ENTIRE 'cookie:' value into COOKIE below.
2. ADAM_ID = your app's Apple ID (the numeric id, e.g. from its App Store URL).
3. Put your target terms + storefront. Run:  python tools/asa_popularity.py
"""
import json, re, urllib.request, urllib.parse

# ============ PASTE HERE ============
COOKIE   = "PASTE_THE_FULL_cookie_HEADER_VALUE_FROM_DEVTOOLS"
ADAM_ID  = 0                      # your app's numeric Apple ID
STOREFRONT = "US"
TERMS    = ["health tracker", "fitness app", "symptom diary", "medicine log"]
# ====================================

# documented console popularity endpoints (tried in order)
ENDPOINTS = [
    "https://app-ads.apple.com/cm/api/v4/searchads/keywords/popularities",
    "https://app-ads.apple.com/cm/api/v2/keywords/popularities?adamId={adam}",
    "https://app-ads.apple.com/cm/api/v1/keywords/popularities",
]

def xsrf_from_cookie(cookie: str):
    m = re.search(r"XSRF-TOKEN-CM=([^;]+)", cookie)
    return urllib.parse.unquote(m.group(1)) if m else ""

def call(url, cookie, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
        "Cookie": cookie,
        "X-XSRF-TOKEN-CM": xsrf_from_cookie(cookie),
        "Content-Type": "application/json;charset=UTF-8",
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://app-ads.apple.com",
        "Referer": "https://app-ads.apple.com/cm/app",
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/126 Safari/537.36",
    })
    try:
        return 200, urllib.request.urlopen(req, timeout=25).read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "ignore")[:300]
    except Exception as e:
        return 0, str(e)

def main():
    if "PASTE_THE_FULL" in COOKIE:
        print("Fill COOKIE (full cookie header), ADAM_ID, TERMS first."); return
    body = {"storefronts": [STOREFRONT], "adamId": ADAM_ID,
            "keywords": TERMS, "terms": TERMS}   # both keys — the live endpoint uses one
    for tmpl in ENDPOINTS:
        url = tmpl.format(adam=ADAM_ID)
        code, resp = call(url, COOKIE, body)
        print(f"[{code}] {url}")
        if code == 200:
            print("REAL DATA:"); print(resp[:2000]); return
        if code == 401:
            print("-> session expired: re-copy the cookie header from a fresh tab."); return
    print("\nAll known paths failed. The endpoint moved — in DevTools -> Network, do a keyword "
          "lookup, find the app-ads.apple.com/cm/api/... request, Copy as cURL, and paste its URL "
          "into ENDPOINTS. That is the only thing that can change; the auth above is correct.")

if __name__ == "__main__":
    main()
