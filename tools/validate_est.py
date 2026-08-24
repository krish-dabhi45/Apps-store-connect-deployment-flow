#!/usr/bin/env python3
"""Validate aso_tool's EST score WITHOUT circularity.

EST = in_titles*2 + reach + log10(difficulty),  where difficulty = avg userRatingCount.
The ground truth is also userRatingCount -> testing EST directly is TAUTOLOGICAL.

So we decompose and test each component against the ground truth:
   full     = the shipped EST score            (expected to 'pass' - circular, meaningless)
   no_diff  = in_titles*2 + reach only         (the HONEST test: do market signals predict demand?)
   titles   = in_titles alone
   reach    = reach alone
If no_diff correlates ~0, then EST carries no independent information: it is just
userRatingCount re-labelled as a 'popularity score', and the volume numbers derived
from it are meaningless.
"""
import sys, math, json, time, urllib.request, urllib.parse, argparse
sys.path.insert(0,"tools")
import aso_tool as AT
def spearman(xs,ys):
    n=len(xs)
    if n<3: return None
    def ranks(v):
        order=sorted(range(n),key=lambda i:v[i]); r=[0.0]*n; i=0
        while i<n:
            j=i
            while j+1<n and v[order[j+1]]==v[order[i]]: j+=1
            avg=(i+j)/2.0+1
            for k in range(i,j+1): r[order[k]]=avg
            i=j+1
        return r
    rx,ry=ranks(xs),ranks(ys); mx=sum(rx)/n; my=sum(ry)/n
    num=sum((a-mx)*(b-my) for a,b in zip(rx,ry))
    den=math.sqrt(sum((a-mx)**2 for a in rx)*sum((b-my)**2 for b in ry))
    return num/den if den else None

def top_app_reach(term,cc="us"):
    u=("https://itunes.apple.com/search?media=software&entity=software"
       f"&country={cc}&limit=3&term="+urllib.parse.quote(term))
    try:
        res=json.loads(urllib.request.urlopen(
            urllib.request.Request(u,headers={"User-Agent":AT._UA}),timeout=20).read()).get("results",[])
    except Exception: return None
    return max((a.get("userRatingCount",0) for a in res[:3]),default=0) or None

ap=argparse.ArgumentParser()
ap.add_argument("--app",default="Strava"); ap.add_argument("--country",default="us")
ap.add_argument("--apps",type=int,default=25); ap.add_argument("--cap",type=int,default=22)
a=ap.parse_args()

app=AT.resolve_app(a.app,a.country)
comps=AT.competitor_set(app,a.country,a.apps)
rows=AT.verify(AT.keywords_used(comps),comps,a.country,a.cap)
print(f"# app={app['trackName']} · {len(comps)} competitors · {len(rows)} verified keywords\n")

gt=[]
for r in rows:
    rc=top_app_reach(r["keyword"],a.country); time.sleep(0.15)
    if rc: r["_gt"]=math.log10(max(rc,1)); gt.append(r)
print(f"ground truth fetched for {len(gt)} keywords (independent: top-app userRatingCount)\n")

def col(f): return [f(r) for r in gt]
y=col(lambda r:r["_gt"])
variants={
 "full EST (CIRCULAR)": col(lambda r: r["in_titles"]*2+r["reach"]+math.log10(max(r["difficulty"],10))),
 "no_diff (HONEST)   ": col(lambda r: r["in_titles"]*2+r["reach"]),
 "in_titles alone    ": col(lambda r: r["in_titles"]),
 "reach alone        ": col(lambda r: r["reach"]),
}
print(f"{'component':22} {'rho vs real demand':>20}   verdict")
res={}
for k,xs in variants.items():
    rho=spearman(xs,y); res[k.strip()]=rho
    v = "n/a" if rho is None else ("REAL SIGNAL" if rho>=0.5 else "WEAK" if rho>=0.3 else "NOISE")
    print(f"{k:22} {('n/a' if rho is None else round(rho,3)):>20}   {v}")

nd=res.get("no_diff (HONEST)")
print("\n"+"="*70)
if nd is None: print("VERDICT: inconclusive (too few keywords).")
elif nd>=0.5: print("VERDICT: EST carries INDEPENDENT signal — market usage predicts demand.")
elif nd>=0.3: print("VERDICT: WEAK independent signal. Report the facts, not the score.")
else:
    print("VERDICT: NO independent signal. EST is userRatingCount re-labelled.")
    print("         The 5-100 'score' and the volumes derived from it are meaningless.")
    print("         -> strip the EST score; report the underlying FACTS instead.")
print("="*70)
