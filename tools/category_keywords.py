#!/usr/bin/env python3
"""Popular keywords in an App Store CATEGORY -> written to a CSV + table FILE.

Real, live, no auth:
  - which keywords the category's top-charting apps rank on (chart-weighted)
  - which app is #1 / trending, and the #1 app per keyword
  - a TRUE 30-day trend, built by snapshotting daily and diffing (no account needed;
    accumulates from the first run). Schedule it once a day and the deltas fill in.

Optional Apple Ads (real 5-100 popularity index + its weekly history):
  pass --ads-token/--ads-org; without them that column reads NO_ADS_ACCOUNT (never faked).

  python tools/category_keywords.py --category HEALTH_AND_FITNESS --country us --top 50
Outputs (no JSON dumped to terminal):
  output/aso/<CATEGORY>_<CC>_<date>.csv         <- open in Excel/Numbers
  output/aso/<CATEGORY>_<CC>_<date>.md          <- readable table
  output/aso/history/<CATEGORY>_<CC>/<date>.json <- snapshot for 30-day diffing
"""
from __future__ import annotations
import json, re, csv, argparse, datetime, urllib.request, urllib.parse, collections
from pathlib import Path

_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/126 Safari/537.36"
_STOP = set(("the a an and or for to of in on at by is it as be we our us you your my this that with amp "
             "app apps free best top get more time can will just all any not new now use from have has "
             "are one out who why how but their they them then than into over about most also make per "
             "set day days show data world need want like love less see makes here full everything spot "
             "favorite journey award let keep find take give know way ways thing things every while when "
             "where which back onto many much still even both each its help start stop join today live "
             "real true easy simple perfect great good better available you'll it's don't").split())
_GENRE = {"BOOKS":6018,"BUSINESS":6000,"DEVELOPER_TOOLS":6026,"EDUCATION":6017,"ENTERTAINMENT":6016,
    "FINANCE":6015,"FOOD_AND_DRINK":6023,"GAMES":6014,"GRAPHICS_AND_DESIGN":6027,
    "HEALTH_AND_FITNESS":6013,"LIFESTYLE":6012,"MAGAZINES_AND_NEWSPAPERS":6021,"MEDICAL":6020,
    "MUSIC":6011,"NAVIGATION":6010,"NEWS":6009,"PHOTO_AND_VIDEO":6008,"PRODUCTIVITY":6007,
    "REFERENCE":6006,"SHOPPING":6024,"SOCIAL_NETWORKING":6005,"SPORTS":6004,"TRAVEL":6003,
    "UTILITIES":6002,"WEATHER":6001}

def _get(u, h=None):
    return urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": _UA, **(h or {})}), timeout=25).read()
def _toks(s):
    return [t for t in re.findall(r"[a-z][a-z']+", (s or "").lower()) if t not in _STOP and len(t) > 2]
def _bigrams(s):
    w = _toks(s); return [f"{a} {b}" for a, b in zip(w, w[1:])]

def genre_id(cat):
    c = cat.strip().upper().replace(" ", "_").replace("&", "AND")
    if c.isdigit(): return int(c), c
    if c in _GENRE: return _GENRE[c], c
    raise SystemExit(f"unknown category '{cat}'. known: {', '.join(sorted(_GENRE))} (or a genre id)")

def top_apps(gid, cc, n, chart):
    entries = json.loads(_get(f"https://itunes.apple.com/{cc}/rss/{chart}/limit={n}/genre={gid}/json"))["feed"].get("entry", [])
    ids = [e["id"]["attributes"]["im:id"] for e in entries]
    meta = {}
    for i in range(0, len(ids), 50):
        for a in json.loads(_get(f"https://itunes.apple.com/lookup?id={','.join(ids[i:i+50])}&country={cc}")).get("results", []):
            meta[a["trackId"]] = a
    return [meta[int(i)] for i in ids if int(i) in meta]

def build_rows(apps):
    pop, n_apps, in_title, best_app, best_rank = (collections.Counter(), collections.Counter(),
                                                   collections.Counter(), {}, {})
    for rank, a in enumerate(apps):
        w = 1.0 / (rank + 1); name = a.get("trackName", "")
        tt, bt = set(_toks(name)), set(_toks(a.get("description", "")[:600]))
        for t in tt | bt | set(_bigrams(name + ". " + a.get("description", "")[:400])):
            pop[t] += w; n_apps[t] += 1
            if t not in best_rank or rank < best_rank[t]:
                best_rank[t] = rank; best_app[t] = f"{name} (#{rank+1})"
        for t in tt: in_title[t] += 1
    rows = [dict(keyword=t, popularity=round(p, 3), apps=n_apps[t], in_titles=in_title[t],
                 trending_app=best_app[t]) for t, p in pop.items() if n_apps[t] >= 2]
    rows.sort(key=lambda r: (-r["in_titles"], -r["popularity"]))
    return rows

def diff_30d(rows, hist_dir: Path, today: datetime.date):
    """Real 30-day delta from the closest snapshot >= ~30 days old (or oldest we have)."""
    snaps = sorted(hist_dir.glob("*.json")) if hist_dir.exists() else []
    base = None; base_date = None
    for p in snaps:
        try: d = datetime.date.fromisoformat(p.stem)
        except ValueError: continue
        age = (today - d).days
        if age >= 1:
            if base is None or age <= 33:      # prefer ~30d old, fall back to oldest available
                base = json.loads(p.read_text()); base_date = d
                if age <= 33: break
    for r in rows:
        if not base:
            r["pop_30d"] = "FIRST_RUN"
        else:
            prev = base.get("keywords", {}).get(r["keyword"])
            if prev is None: r["pop_30d"] = "NEW"
            else:
                d = round(r["popularity"] - prev, 3)
                r["pop_30d"] = f"{'+' if d>=0 else ''}{d} ({(today-base_date).days}d)"
    return rows, base_date

def ads_index(rows, cc, token, org):
    if not (token and org):
        for r in rows: r["ads_index_30d"] = "NO_ADS_ACCOUNT"
        return rows
    terms = [r["keyword"] for r in rows[:200]]
    body = json.dumps({"filters":[{"field":"countryOrRegion","operator":"EQUALS","value":cc.upper()},
                                  {"field":"searchTerm","operator":"IN","value":terms}],
                       "timeRange":{"granularity":"WEEKLY"},"pagination":{"offset":0,"pageSize":1000}}).encode()
    req = urllib.request.Request("https://api.ads.apple.com/v1/insights/apps/search-term-popularity/query",
        data=body, method="POST", headers={"Authorization":f"Bearer {token}",
        "X-AP-Context":f"adAccountId={org}","Content-Type":"application/json"})
    data = json.loads(urllib.request.urlopen(req, timeout=30).read())
    series = collections.defaultdict(list)
    for row in data.get("data", {}).get("rows", data.get("rows", [])):
        series[row.get("searchTerm","").lower()].append(row.get("searchPopularity1to100"))
    for r in rows:
        s = [x for x in series.get(r["keyword"], []) if isinstance(x,(int,float))]
        r["ads_index_30d"] = f"{s[0]}->{s[-1]} ({'+' if s[-1]>=s[0] else ''}{s[-1]-s[0]})" if len(s)>=2 else "—"
    return rows

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--category", required=True); ap.add_argument("--country", default="us")
    ap.add_argument("--top", type=int, default=50); ap.add_argument("--paid", action="store_true")
    ap.add_argument("--ads-token", default=""); ap.add_argument("--ads-org", default="")
    ap.add_argument("--outdir", default="output/aso")
    a = ap.parse_args()
    gid, cname = genre_id(a.category)
    cc = a.country.lower()
    chart = "toppaidapplications" if a.paid else "topfreeapplications"
    apps = top_apps(gid, cc, min(a.top, 200), chart)
    rows = build_rows(apps)

    today = datetime.datetime.now().date()   # local Python, allowed
    stamp = today.isoformat()
    out = Path(a.outdir); hist = out / "history" / f"{cname}_{cc}"
    hist.mkdir(parents=True, exist_ok=True)
    rows, base_date = diff_30d(rows, hist, today)
    rows = ads_index(rows, cc, a.ads_token, a.ads_org)

    # snapshot for tomorrow's diff
    (hist / f"{stamp}.json").write_text(json.dumps(
        {"date": stamp, "keywords": {r["keyword"]: r["popularity"] for r in rows},
         "top_apps": [x.get("trackName","") for x in apps[:10]]}))

    cols = ["keyword","popularity","apps","in_titles","trending_app","pop_30d","ads_index_30d"]
    csv_path = out / f"{cname}_{cc}_{stamp}.csv"
    with open(csv_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols); w.writeheader()
        for r in rows: w.writerow({k: r[k] for k in cols})
    md_path = out / f"{cname}_{cc}_{stamp}.md"
    with open(md_path, "w") as f:
        f.write(f"# {cname} · {cc.upper()} · {stamp}\n\n")
        f.write(f"**Trending #1 app:** {apps[0].get('trackName','?')}  \n")
        f.write(f"**Top 5 apps:** {', '.join(x.get('trackName','') for x in apps[:5])}  \n")
        f.write(f"**Apps scanned:** {len(apps)} · **30-day baseline:** "
                f"{base_date.isoformat() if base_date else 'none yet (first run)'}\n\n")
        f.write("| keyword | popularity | apps | titles | trending app (top user) | pop Δ30d | ads index 30d |\n")
        f.write("|---|--:|--:|--:|---|---|---|\n")
        for r in rows[:60]:
            f.write(f"| {r['keyword']} | {r['popularity']} | {r['apps']} | {r['in_titles']} | "
                    f"{r['trending_app']} | {r['pop_30d']} | {r['ads_index_30d']} |\n")

    # terminal: summary only, NO data dump
    print(f"category : {cname}  ({cc.upper()}, {'paid' if a.paid else 'free'} chart)")
    print(f"trending : #1 = {apps[0].get('trackName','?')}")
    print(f"keywords : {len(rows)} popular terms  |  scanned {len(apps)} top apps")
    print(f"30-day   : {'baseline '+base_date.isoformat() if base_date else 'FIRST RUN — run daily to fill Δ30d'}"
          f"  |  ads index: {'ON' if (a.ads_token and a.ads_org) else 'NO_ADS_ACCOUNT'}")
    print(f"written  : {csv_path}")
    print(f"           {md_path}")

if __name__ == "__main__":
    main()
