#!/usr/bin/env python3
"""VALIDATE the shadow index. Is it real signal or a vague number?

Two independent tests — neither uses autocomplete, so neither can flatter the index:

  TEST 1  EXTERNAL VALIDITY  (does it track real-world demand?)
     For each ranked keyword, find the top app that ranks for it and take its
     userRatingCount — an INDEPENDENT measure of how many humans that term reaches.
     Spearman-correlate shadow score vs log(ratings).
     A real demand index correlates. A vague number correlates ~0.

  TEST 2  RELIABILITY  (is it stable or noise?)
     Run the index twice, independently. Spearman-correlate run A vs run B.
     A measurement repeats. A random number does not.

  VERDICT thresholds (stated up front, so the result cannot be rationalised after):
     external  rho >= 0.5  -> real signal        0.3-0.5 weak      < 0.3 no better than noise
     stability rho >= 0.8  -> reliable           0.5-0.8 shaky     < 0.5 unusable
"""
from __future__ import annotations
import sys, json, math, time, urllib.request, urllib.parse, argparse
sys.path.insert(0,"tools")
import shadow_index as SI

def spearman(xs,ys):
    """Rank correlation. Returns rho in [-1,1]."""
    n=len(xs)
    if n<3: return None
    def ranks(v):
        order=sorted(range(n),key=lambda i:v[i])
        r=[0.0]*n; i=0
        while i<n:                                   # average ties
            j=i
            while j+1<n and v[order[j+1]]==v[order[i]]: j+=1
            avg=(i+j)/2.0+1
            for k in range(i,j+1): r[order[k]]=avg
            i=j+1
        return r
    rx,ry=ranks(xs),ranks(ys)
    mx=sum(rx)/n; my=sum(ry)/n
    num=sum((a-mx)*(b-my) for a,b in zip(rx,ry))
    den=math.sqrt(sum((a-mx)**2 for a in rx)*sum((b-my)**2 for b in ry))
    return num/den if den else None

def top_app_reach(term,cc="us"):
    """INDEPENDENT ground truth: how many real users does this term's top app have."""
    u=("https://itunes.apple.com/search?media=software&entity=software"
       f"&country={cc}&limit=3&term="+urllib.parse.quote(term))
    try:
        res=json.loads(urllib.request.urlopen(
            urllib.request.Request(u,headers={"User-Agent":SI._UA}),timeout=20).read()).get("results",[])
    except Exception:
        return None
    if not res: return None
    return max(a.get("userRatingCount",0) for a in res[:3])

def run_index(seed,cc,maxt,niche_only=False):
    SI._CACHE.clear(); SI._CALLS[0]=0
    rows=SI.score(SI.build([seed],cc,12,maxt))
    if niche_only:
        # ONLY terms sharing the seed prefix -> they genuinely co-occur in the same
        # hint lists, which is the only scope where autocomplete ordering can compare them.
        rows=[r for r in rows if seed.lower() in r["keyword"].lower()]
    return {r["keyword"]:r["shadow"] for r in rows}

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--seed",default="sleep"); ap.add_argument("--country",default="us")
    ap.add_argument("--max-terms",type=int,default=40)
    ap.add_argument("--niche-only",action="store_true")
    a=ap.parse_args()

    print(f"# VALIDATING shadow index · seed='{a.seed}' · {a.country.upper()}\n")
    print("run A ...", flush=True)
    A=run_index(a.seed,a.country,a.max_terms,a.niche_only)
    print(f"  {len(A)} terms ranked")
    print("run B (independent repeat) ...", flush=True)
    B=run_index(a.seed,a.country,a.max_terms,a.niche_only)
    print(f"  {len(B)} terms ranked\n")

    # ---- TEST 2: reliability
    common=[k for k in A if k in B]
    rel=spearman([A[k] for k in common],[B[k] for k in common])
    print(f"TEST 2  RELIABILITY   n={len(common)}  rho={rel if rel is None else round(rel,3)}")
    print(f"        verdict: {'RELIABLE' if rel and rel>=0.8 else 'SHAKY' if rel and rel>=0.5 else 'UNUSABLE'}\n")

    # ---- TEST 1: external validity
    print("fetching independent ground truth (top-app reach per keyword) ...", flush=True)
    xs,ys,shown=[],[],[]
    for k in sorted(A,key=lambda z:-A[z])[:25]:
        rc=top_app_reach(k,a.country); time.sleep(0.15)
        if not rc: continue
        xs.append(A[k]); ys.append(math.log10(max(rc,1))); shown.append((k,A[k],rc))
    ext=spearman(xs,ys)
    print(f"\nTEST 1  EXTERNAL VALIDITY  n={len(xs)}  rho={ext if ext is None else round(ext,3)}")
    print(f"        verdict: {'REAL SIGNAL' if ext and ext>=0.5 else 'WEAK' if ext and ext>=0.3 else 'NO BETTER THAN NOISE'}\n")
    print(f"{'keyword':28} {'shadow':>7} {'top-app ratings':>16}")
    for k,s,rc in shown[:18]:
        print(f"{k[:28]:28} {s:>7} {rc:>16,}")

    print("\n" + "="*64)
    okr = rel is not None and rel>=0.8
    oke = ext is not None and ext>=0.5
    if okr and oke:   print("VERDICT: VIABLE — stable and tracks real demand.")
    elif okr and not oke: print("VERDICT: STABLE BUT NOT VALID — it repeats itself but does not\n"
                               "         track real demand. The number is internally consistent noise.")
    elif oke and not okr: print("VERDICT: SIGNAL BUT UNSTABLE — correlates with demand yet varies\n"
                               "         between runs; needs more query volume to settle.")
    else: print("VERDICT: NOT VIABLE — the score is a vague number. Do not ship it.")
    print("="*64)

if __name__=="__main__":
    main()
