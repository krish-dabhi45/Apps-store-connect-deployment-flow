#!/usr/bin/env python3
"""TOP KEYWORDS = the terms the top-charting apps USE, that are really SEARCHED,
with each keyword's WEEKLY popularity score.

  keyword  |  top apps using it  |  weekly score (Apple 5-100)  |  weekly trend

Two halves:
  (A) FREE, live now: which keywords the category's top apps use, rank-weighted.
  (B) WEEKLY SCORE: Apple's searchPopularity via YOUR free Search Ads session.
      Paste the console cookie header into --cookie (see tools/asa_popularity.py).
      Without it, the 'weekly_score' column shows the free usage signal instead.

  python tools/top_keywords.py --category HEALTH_AND_FITNESS --country us --top 50
  python tools/top_keywords.py --seeds "ai browser,private browser" --cookie "<cookie header>" --adam-id 12345
"""
from __future__ import annotations
import json, re, csv, argparse, urllib.request, urllib.parse, collections
from pathlib import Path

_UA="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/126 Safari/537.36"
_STOP=set(("the a an and or for to of in on at by is it as be we our us you your my this that with amp app "
           "apps free best top get more time can will just all any not new now use from have has are one out "
           "who why how but their they them then than into over about most also make per set day days show data "
           "world need want like love less see makes here full everything help start keep find your").split())
_GENRE={"BUSINESS":6000,"EDUCATION":6017,"ENTERTAINMENT":6016,"FINANCE":6015,"FOOD_AND_DRINK":6023,
    "GAMES":6014,"HEALTH_AND_FITNESS":6013,"LIFESTYLE":6012,"MEDICAL":6020,"MUSIC":6011,"NAVIGATION":6010,
    "NEWS":6009,"PHOTO_AND_VIDEO":6008,"PRODUCTIVITY":6007,"REFERENCE":6006,"SHOPPING":6024,
    "SOCIAL_NETWORKING":6005,"SPORTS":6004,"TRAVEL":6003,"UTILITIES":6002,"WEATHER":6001,"BOOKS":6018}

def _get(u,h=None):
    return urllib.request.urlopen(urllib.request.Request(u,headers={"User-Agent":_UA,**(h or {})}),timeout=25).read()
def _toks(s):
    return [t for t in re.findall(r"[a-z][a-z']+",(s or "").lower()) if t not in _STOP and len(t)>2]
def _bigrams(s):
    w=_toks(s); return [f"{a} {b}" for a,b in zip(w,w[1:])]

def top_apps_by_category(cat,cc,n):
    gid=_GENRE.get(cat.upper().replace(" ","_").replace("&","AND")) or (int(cat) if cat.isdigit() else None)
    if not gid: raise SystemExit(f"unknown category {cat}")
    ids=[e["id"]["attributes"]["im:id"] for e in json.loads(_get(
        f"https://itunes.apple.com/{cc}/rss/topfreeapplications/limit={n}/genre={gid}/json"))["feed"].get("entry",[])]
    meta={}
    for i in range(0,len(ids),50):
        for a in json.loads(_get(f"https://itunes.apple.com/lookup?id={','.join(ids[i:i+50])}&country={cc}")).get("results",[]):
            meta[a["trackId"]]=a
    return [meta[int(i)] for i in ids if int(i) in meta]

def top_apps_by_seeds(seeds,cc,n=12):
    seen={}
    for s in seeds:
        for a in json.loads(_get("https://itunes.apple.com/search?media=software&entity=software"
                                 f"&country={cc}&limit={n}&term="+urllib.parse.quote(s))).get("results",[]):
            seen.setdefault(a["trackId"],a)
    return list(seen.values())

def keywords_used_by_top_apps(apps):
    """Which keywords the top apps USE, weighted by chart/relevance rank + who uses it."""
    pop=collections.Counter(); n_apps=collections.Counter(); in_title=collections.Counter(); example={}
    for rank,a in enumerate(apps):
        w=1.0/(rank+1); name=a.get("trackName","")
        tt=set(_toks(name)); bt=set(_toks(a.get("description","")[:600])); ph=set(_bigrams(name+". "+a.get("description","")[:400]))
        for t in tt|bt|ph:
            pop[t]+=w; n_apps[t]+=1
            if t not in example: example[t]=f"{name} (#{rank+1})"
        for t in tt: in_title[t]+=1
    rows=[dict(keyword=t,used_by=n_apps[t],in_titles=in_title[t],usage=round(pop[t],2),top_app=example[t])
          for t in pop if n_apps[t]>=2]
    rows.sort(key=lambda r:(-r["in_titles"],-r["usage"]))
    return rows

def apple_weekly_score(terms,cc,cookie,adam_id):
    """Real Apple searchPopularity (5-100) + weekly trend via your console session."""
    xsrf=""; m=re.search(r"XSRF-TOKEN-CM=([^;]+)",cookie or "")
    if m: xsrf=urllib.parse.unquote(m.group(1))
    body=json.dumps({"storefronts":[cc.upper()],"adamId":adam_id,"keywords":terms,"terms":terms}).encode()
    for url in ("https://app-ads.apple.com/cm/api/v4/searchads/keywords/popularities",
                "https://app-ads.apple.com/cm/api/v2/keywords/popularities?adamId="+str(adam_id)):
        try:
            req=urllib.request.Request(url,data=body,method="POST",headers={
                "Cookie":cookie,"X-XSRF-TOKEN-CM":xsrf,"Content-Type":"application/json;charset=UTF-8",
                "Accept":"application/json","Origin":"https://app-ads.apple.com",
                "Referer":"https://app-ads.apple.com/cm/app","X-Requested-With":"XMLHttpRequest","User-Agent":_UA})
            data=json.loads(urllib.request.urlopen(req,timeout=25).read())
            out={}
            # parse whatever shape returns: {data:[{keyword/term, popularity/searchPopularity, ...}]}
            rows=data.get("data") or data.get("results") or (data if isinstance(data,list) else [])
            for r in rows if isinstance(rows,list) else []:
                kw=(r.get("keyword") or r.get("term") or "").lower()
                sc=r.get("searchPopularity") or r.get("popularity") or r.get("searchPopularity1to100")
                out[kw]=sc
            if out: return out, url
        except Exception as e:
            last=str(e)
    return None, last if 'last' in dir() else "no response"

def main():
    ap=argparse.ArgumentParser()
    g=ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--category"); g.add_argument("--seeds")
    ap.add_argument("--country",default="us"); ap.add_argument("--top",type=int,default=50)
    ap.add_argument("--cookie",default=""); ap.add_argument("--adam-id",type=int,default=0)
    ap.add_argument("--limit",type=int,default=40,help="keywords to score")
    a=ap.parse_args()
    apps = top_apps_by_category(a.category,a.country,min(a.top,200)) if a.category \
           else top_apps_by_seeds([s.strip() for s in a.seeds.split(",")],a.country)
    rows=keywords_used_by_top_apps(apps)[:a.limit]
    label=a.category or a.seeds

    scores,note=(None,"")
    if a.cookie:
        scores,src=apple_weekly_score([r["keyword"] for r in rows],a.country,a.cookie,a.adam_id)
        note=f"weekly score: LIVE from {src}" if scores else f"weekly score FAILED ({src}) — capture the real cURL"
    else:
        note="weekly score: paste --cookie to fill with Apple's real 5-100 (else usage signal shown)"

    outdir=Path("output/aso"); outdir.mkdir(parents=True,exist_ok=True)
    fp=outdir/f"top_keywords_{re.sub('[^a-z0-9]+','_',label.lower())}_{a.country}.csv"
    with open(fp,"w",newline="") as f:
        w=csv.writer(f); w.writerow(["keyword","used_by_apps","in_titles","top_app_using_it","weekly_score"])
        for r in rows:
            sc = (scores.get(r["keyword"],"—") if scores else f"usage:{r['usage']}")
            w.writerow([r["keyword"],r["used_by"],r["in_titles"],r["top_app"],sc])
    print(f"# TOP KEYWORDS used by top apps in [{label}] ({a.country.upper()}) · {len(apps)} apps scanned")
    print(f"# {note}\n")
    print(f"{'keyword':22} {'used_by':>7} {'titles':>6}  {'weekly_score':>12}  top app using it")
    for r in rows[:25]:
        sc = (scores.get(r["keyword"],"—") if scores else f"usage {r['usage']}")
        print(f"{r['keyword'][:22]:22} {r['used_by']:>7} {r['in_titles']:>6}  {str(sc):>12}  {r['top_app'][:32]}")
    print(f"\nwritten: {fp}")

if __name__=="__main__":
    main()
