#!/usr/bin/env python3
"""ASO TOOL — input an APP NAME, get the trending keywords its market ranks on,
each with a popularity score and an estimated search volume.

  python tools/aso_tool.py --app "Strava" --country us
  python tools/aso_tool.py --app "Strava" --cookie "<app-ads cookie header>" --adam-id 12345

PIPELINE
  1. resolve the app by name                      (iTunes Search, live)
  2. build its competitor set: top apps in its category + its search rivals  (20-30 apps)
  3. extract the keywords those top apps actually USE (title-weighted)
  4. reverse-SERP verify: keep only terms that really surface this market
  5. popularity score:
       --cookie given -> REAL Apple searchPopularity 5-100   (score_src=APPLE)
       otherwise      -> derived proxy mapped to 5-100       (score_src=EST)
  6. volume = SplitMetrics regression (n=30,805 US terms, 2019):
       weekly_impressions = 254.4443 * e^(0.0615 * score);  daily = weekly/7
     NOTE: that regression predicts ad IMPRESSIONS (a close proxy for search
     volume), from 2019 US data, before Apple's Oct-2025 rescaling. Treat the
     volume columns as an ORDER-OF-MAGNITUDE estimate; the score is the hard number.
"""
from __future__ import annotations
import json, re, csv, math, time, argparse, urllib.request, urllib.parse, collections
from pathlib import Path

_UA="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/126 Safari/537.36"
_STOP=set(("the a an and or for to of in on at by is it as be we our us you your my this that with amp app "
           "apps free best top get more time can will just all any not new now use from have has are one out "
           "who why how but their they them then than into over about most also make per set day days show "
           "data world need want like love less see makes here full everything help start keep find take give "
           "know way ways thing things every while when where which back onto many much still even both each "
           "its today live real true easy simple perfect great good better available new").split())
SM_A, SM_B = 254.4443, 0.0615          # SplitMetrics regression constants

def _http(u,h=None,tries=3,data=None,method=None):
    for i in range(tries):
        try:
            r=urllib.request.Request(u,data=data,method=method,headers={"User-Agent":_UA,**(h or {})})
            return urllib.request.urlopen(r,timeout=25).read()
        except urllib.error.HTTPError as e:
            if e.code in (401,403,404): raise
            time.sleep(1.0*(i+1))
        except Exception:
            time.sleep(1.0*(i+1))
    return b""

def _toks(s):
    return [t for t in re.findall(r"[a-z][a-z']+",(s or "").lower()) if t not in _STOP and len(t)>2]
def _bigrams(s):
    w=_toks(s); return [f"{a} {b}" for a,b in zip(w,w[1:])]

def volume(score):
    """SplitMetrics regression -> (weekly, daily). Score below Apple's floor -> 0."""
    if not score or score < 5: return 0,0
    wk = SM_A*math.exp(SM_B*float(score))
    return int(wk), int(wk/7)

def search(term,cc,limit=25):
    u=("https://itunes.apple.com/search?media=software&entity=software"
       f"&country={cc}&limit={limit}&term="+urllib.parse.quote(term))
    try: return json.loads(_http(u)).get("results",[])
    except Exception: return []

def chart(genre,cc,n):
    try:
        ids=[e["id"]["attributes"]["im:id"] for e in json.loads(_http(
            f"https://itunes.apple.com/{cc}/rss/topfreeapplications/limit={n}/genre={genre}/json"))["feed"].get("entry",[])]
    except Exception: return []
    out=[]
    for i in range(0,len(ids),50):
        try:
            out+=json.loads(_http(f"https://itunes.apple.com/lookup?id={','.join(ids[i:i+50])}&country={cc}")).get("results",[])
        except Exception: pass
    order={str(t):i for i,t in enumerate(ids)}
    out.sort(key=lambda a:order.get(str(a.get("trackId")),999))
    return out

def resolve_app(name,cc):
    res=search(name,cc,5)
    if not res: raise SystemExit(f"no app found for '{name}' in {cc.upper()}")
    return res[0]

def competitor_set(app,cc,want=30):
    """Top apps in the app's category + its direct search rivals."""
    apps={}; 
    for a in chart(app.get("primaryGenreId"),cc,want): apps.setdefault(a["trackId"],a)
    name=app.get("trackName","")
    seeds=[" ".join(name.split()[:2]), app.get("primaryGenreName","").lower()]
    for s in [x for x in seeds if x]:
        for a in search(s,cc,15): apps.setdefault(a["trackId"],a)
    apps.pop(app.get("trackId"),None)                 # exclude the app itself
    return list(apps.values())[:want]

def keywords_used(apps):
    pop=collections.Counter(); used=collections.Counter(); titles=collections.Counter(); who={}
    for rank,a in enumerate(apps):
        w=1.0/(rank+1); nm=a.get("trackName","")
        tt=set(_toks(nm)); bt=set(_toks(a.get("description","")[:700]))
        ph=set(_bigrams(nm+". "+a.get("description","")[:400]))
        for t in tt|bt|ph:
            pop[t]+=w; used[t]+=1
            if t not in who: who[t]=f"{nm} (#{rank+1})"
        for t in tt: titles[t]+=1
    rows=[dict(keyword=t,used_by=used[t],in_titles=titles[t],usage=round(pop[t],3),top_app=who[t])
          for t in pop if used[t]>=2]
    rows.sort(key=lambda r:(-r["in_titles"],-r["usage"]))
    return rows

def verify(rows,apps,cc,cap):
    """Reverse-SERP: keep terms whose search actually surfaces this market."""
    ids={a["trackId"] for a in apps}; out=[]
    for r in rows[:cap]:
        res=search(r["keyword"],cc,20); time.sleep(0.12)
        overlap=len({a["trackId"] for a in res}&ids)
        if overlap<2: continue
        top3=res[:3]
        r["reach"]=overlap
        r["difficulty"]=sum(a.get("userRatingCount",0) for a in top3)//max(len(top3),1)
        r["tier"]="EASY" if r["difficulty"]<20000 else "MED" if r["difficulty"]<200000 else "HARD"
        out.append(r)
    return out

# proxy_score() REMOVED 2026-08-21 — failed validation.
# Tested vs independent ground truth (top-app userRatingCount) across 5 apps:
#   Strava 0.637 | EveryDollar 0.780 | Chrome 0.493 | VSCO -0.175 | Duolingo -0.386
# Components equally unstable (reach +0.733..-0.555, in_titles +0.802..-0.385).
# It predicted demand backwards on 2 of 5 apps -> not a valid estimator.
# The tool now reports MEASURED FACTS, and a real score ONLY with --cookie.

def apple_scores(terms,cc,cookie,adam):
    m=re.search(r"XSRF-TOKEN-CM=([^;]+)",cookie or ""); xsrf=urllib.parse.unquote(m.group(1)) if m else ""
    body=json.dumps({"storefronts":[cc.upper()],"adamId":adam,"keywords":terms,"terms":terms}).encode()
    hdr={"Cookie":cookie,"X-XSRF-TOKEN-CM":xsrf,"Content-Type":"application/json;charset=UTF-8",
         "Accept":"application/json","Origin":"https://app-ads.apple.com",
         "Referer":"https://app-ads.apple.com/cm/app","X-Requested-With":"XMLHttpRequest"}
    err=""
    for url in ("https://app-ads.apple.com/cm/api/v4/searchads/keywords/popularities",
                f"https://app-ads.apple.com/cm/api/v2/keywords/popularities?adamId={adam}"):
        try:
            raw=_http(url,hdr,tries=1,data=body,method="POST")
            d=json.loads(raw); rows=d.get("data") or d.get("results") or (d if isinstance(d,list) else [])
            got={}
            for r in (rows if isinstance(rows,list) else []):
                kw=(r.get("keyword") or r.get("term") or "").lower()
                sc=r.get("searchPopularity") or r.get("popularity") or r.get("searchPopularity1to100")
                if kw and sc is not None: got[kw]=sc
            if got: return got,f"LIVE {url}"
            err=f"200 but no parsable rows from {url}"
        except Exception as e:
            err=f"{type(e).__name__} {e} @ {url}"
    return None,err

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--app",required=True); ap.add_argument("--country",default="us")
    ap.add_argument("--apps",type=int,default=30,help="competitor apps to mine (20-30)")
    ap.add_argument("--cap",type=int,default=30,help="candidates to reverse-SERP verify")
    ap.add_argument("--cookie",default=""); ap.add_argument("--adam-id",type=int,default=0)
    a=ap.parse_args()

    app=resolve_app(a.app,a.country)
    print(f"app      : {app['trackName']}  (id {app['trackId']}, {app.get('primaryGenreName')})")
    comps=competitor_set(app,a.country,a.apps)
    print(f"market   : {len(comps)} competitor apps  |  top: {', '.join(c['trackName'][:22] for c in comps[:3])}")
    rows=verify(keywords_used(comps),comps,a.country,a.cap)
    print(f"keywords : {len(rows)} verified (used by top apps AND surfacing this market)")

    src_note=""
    if a.cookie:
        got,info=apple_scores([r["keyword"] for r in rows],a.country,a.cookie,a.adam_id)
        if got:
            for r in rows:
                r["score"]=got.get(r["keyword"]); r["score_src"]="APPLE"
            rows=[r for r in rows if r["score"] is not None]
            src_note=f"score: REAL Apple ({info})"
        else:
            for r in rows: r["score"]=None; r["score_src"]="-"
            src_note=f"score: UNAVAILABLE — Apple call failed: {info}  (facts below are still real)"
    else:
        for r in rows: r["score"]=None; r["score_src"]="-"
        src_note=("score: NOT SHOWN — no --cookie. There is no valid free estimator "
                  "(the proxy failed validation), so no number is invented.")
    print(f"{src_note}\n")

    for r in rows:
        r["weekly"],r["daily"]=(volume(r["score"]) if r["score_src"]=="APPLE" else (None,None))
    rows.sort(key=lambda r:(-(r["score"] or 0),-r["in_titles"],-r["used_by"]))

    out=Path("output/aso"); out.mkdir(parents=True,exist_ok=True)
    fp=out/f"aso_{re.sub('[^a-z0-9]+','_',a.app.lower())}_{a.country}.csv"
    cols=["keyword","score","score_src","weekly","daily","used_by","in_titles","reach","difficulty","tier","top_app"]
    with open(fp,"w",newline="") as f:
        w=csv.DictWriter(f,fieldnames=cols,extrasaction="ignore"); w.writeheader(); w.writerows(rows)

    has_real=any(r["score_src"]=="APPLE" for r in rows)
    if has_real:
        print(f"{'keyword':22} {'score':>6} {'~weekly':>9} {'~daily':>7} {'apps':>5} {'titles':>6} {'tier':>5}  top app")
        for r in rows[:25]:
            print(f"{r['keyword'][:22]:22} {str(r['score']):>6} {r['weekly'] or 0:>9,} {r['daily'] or 0:>7,} "
                  f"{r['used_by']:>5} {r['in_titles']:>6} {r['tier']:>5}  {r['top_app'][:24]}")
    else:
        print("MEASURED FACTS (no estimated numbers):")
        print(f"{'keyword':24} {'used_by':>7} {'titles':>6} {'reach':>6} {'top-3 ratings':>14} {'tier':>5}  top app")
        for r in rows[:25]:
            print(f"{r['keyword'][:24]:24} {r['used_by']:>7} {r['in_titles']:>6} {r['reach']:>6} "
                  f"{r['difficulty']:>14,} {r['tier']:>5}  {r['top_app'][:22]}")
    print(f"\nwritten: {fp}")
    if has_real:
        print("volume = 254.4443*e^(0.0615*score)  [SplitMetrics regression, n=30,805 US terms, 2019]")
        print("         predicts ad IMPRESSIONS ~ search volume; order-of-magnitude, not exact.")
    else:
        print("used_by/titles/reach/ratings are MEASURED. No volume shown: it requires a real")
        print("Apple score (--cookie). No free estimator passed validation, so none is faked.")

if __name__=="__main__":
    main()
