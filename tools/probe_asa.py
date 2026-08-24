#!/usr/bin/env python3
"""Probe the Apple Search Ads console API with YOUR live session, locally.

Run on your own machine so the cookie never leaves it:
    1) save your full cookie header into cookie.txt (same dir), OR set COOKIE_FILE
    2) python tools/probe_asa.py
It prints the HTTP status + a snippet for each candidate endpoint. Paste me the
STATUS LINES only (not the cookie / not the full body).
"""
import json, os, urllib.request, urllib.error

COOKIE_FILE = os.environ.get("COOKIE_FILE", "cookie.txt")
ORG = "23587940"                     # your searchads.soid
UA  = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/126 Safari/537.36"

COOKIE = open(COOKIE_FILE).read().strip()

def xsrf():
    for part in COOKIE.split(";"):
        k,_,v = part.strip().partition("=")
        if k in ("XSRF-TOKEN-CM","XSRF-TOKEN"): return v
    return ""

def hit(url, method="GET", body=None, ctx=None):
    h = {"Cookie":COOKIE,"User-Agent":UA,"Accept":"application/json, text/plain, */*",
         "Origin":"https://app-ads.apple.com","Referer":"https://app-ads.apple.com/cm/app",
         "X-Requested-With":"XMLHttpRequest"}
    if xsrf(): h["X-XSRF-TOKEN-CM"] = xsrf()
    if ctx:    h["X-AP-Context"] = ctx
    if body is not None: h["Content-Type"] = "application/json;charset=UTF-8"
    data = json.dumps(body).encode() if body is not None else None
    try:
        r = urllib.request.urlopen(urllib.request.Request(url,data=data,method=method,headers=h),timeout=25)
        return r.getcode(), r.read().decode("utf-8","ignore")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8","ignore")
    except Exception as e:
        return 0, str(e)

print(f"XSRF-TOKEN-CM present in cookie: {'YES' if xsrf() else 'NO (POSTs may 403)'}\n")

print("=== 1. AUTH CHECK — is the session valid at all? ===")
for u in ["https://app-ads.apple.com/cm/api/v4/user/acl",
          "https://app-ads.apple.com/cm/api/v1/user/acl"]:
    c,t = hit(u, ctx=f"orgId={ORG}")
    print(f"[{c}] {u}\n     {t[:160]}\n")

print("=== 2. KEYWORD POPULARITY — the number we want ===")
terms = ["fitness","health tracker","sleep","budget"]
bodies = [
    ("v4 searchads", "https://app-ads.apple.com/cm/api/v4/searchads/keywords/popularities",
        {"storefronts":["US"],"keywords":terms,"terms":terms}),
    ("v2 popularities", "https://app-ads.apple.com/cm/api/v2/keywords/popularities",
        {"storefronts":["US"],"terms":terms}),
    ("v4 recommendations", "https://app-ads.apple.com/cm/api/v4/keywords/recommendations",
        {"storefronts":["US"],"keywords":terms}),
]
for name,url,body in bodies:
    c,t = hit(url, "POST", body, ctx=f"orgId={ORG}")
    print(f"[{c}] {name}: {url}\n     {t[:220]}\n")
print("Paste me only the [status] lines above.")
