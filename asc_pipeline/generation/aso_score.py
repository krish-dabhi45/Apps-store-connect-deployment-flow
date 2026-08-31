"""Pure scoring and tokenizing for the ASO keyword harvest — no network, no state.

Split out of aso_keywords.py so the popularity model can be read and tested on
its own: `_popularity` is a fitted regression whose weights are the one thing here
that is not obvious from reading it.

Everything that makes a request lives in aso_keywords.AsoEngine. There is no CLI
here — `tools/aso_rank.py` runs the real engine on any description and supersedes
the input.json-driven one this module used to carry.
"""
from __future__ import annotations
import re, math

# Deliberately NOT validators.semantic.STOPWORDS. That list decides whether a
# repeated word wastes a ranking slot; this one is a tuned input to the
# popularity/opportunity scoring below, and the weights were fitted against it.
# Merging them would silently re-fit the ranking.
_STOP = set(("the a an and or for to of in on at by is it as be we our us you your my this that with "
             "app apps free best top get more time can will just all any not new now use from have amp "
             "has are one out who why how but their they them then than into over about most also make "
             "per set day days your the built around show data stays free tracks pro adds").split())
_SF = {"us": "143441", "gb": "143444", "in": "143467", "de": "143443", "ca": "143455"}

def _band(v, bands, maxv):
    """log-interpolated 0..maxv score across (threshold, score) bands."""
    if v <= 0: return 0.0
    if v >= bands[-1][0]: return maxv
    for i, (th, sc) in enumerate(bands):
        if v < th:
            if i == 0: return (v / th) * sc
            pt, ps = bands[i - 1]
            return ps + (math.log(v / pt) / math.log(th / pt)) * (sc - ps)
    return maxv

# respectaso PopularityEstimator V2 — weights fitted vs 327 real Apple searchPopularity1to100
# values (Spearman 0.61). Account-free ESTIMATE of the 5-100 Apple popularity scale.
_POP_W = {"intercept": 3.6672, "f_result": 1.0404, "f_leader": -1.9714, "f_title": 0.6129,
          "f_depth": 2.9001, "f_spec": 0.8644, "f_exact": -0.338, "x_top1_exact": 2.1709,
          "x_leader_mag": 8.1524}
_SPEC = {1: 0, 2: -3, 3: -8, 4: -15, 5: -22, 6: -28}

def _popularity(competitors, keyword):
    """Estimate a keyword's Apple-scale popularity (1-100) from its live SERP landscape."""
    n = len(competitors)
    if n == 0: return None
    kw = keyword.lower().strip(); kw_words = kw.split(); wc = len(kw_words) or 1
    f_result = min(25, n * 2.5)
    top_half = competitors[:max(n // 2, 1)]
    max_rev = max(c.get("userRatingCount", 0) for c in top_half)
    f_leader = _band(max_rev, [(10, 1), (100, 5), (1000, 10), (10000, 17), (100000, 24), (1000000, 30)], 30)
    tmatch = exact = 0; rel_sum = 0.0; best_exact = 0
    for i, c in enumerate(competitors):
        title = (c.get("trackName", "") or "").lower(); ttok = set(re.findall(r"[a-z']+", title))
        is_exact = kw in title; all_words = bool(kw_words) and all(w in ttok for w in kw_words)
        rel_sum += 1.0 if is_exact else 0.7 if all_words else (len(set(kw_words) & ttok) / len(kw_words) if kw_words else 0)
        if is_exact:
            tmatch += 1; exact += 1
            if i < 5: best_exact = max(best_exact, c.get("userRatingCount", 0))
        elif all_words:
            tmatch += 1
    f_title = min(20, (tmatch / n) * 40)
    counts = sorted(c.get("userRatingCount", 0) for c in competitors)
    median = counts[n // 2] if n % 2 else (counts[n // 2 - 1] + counts[n // 2]) / 2
    f_depth = _band(median, [(10, 0.5), (100, 3), (1000, 5), (10000, 8), (50000, 10)], 10)
    f_spec = _SPEC.get(wc, -28)
    f_exact = min(15, (exact / n) * 50)
    damp = min(1.0, n / 10); f_title *= damp; f_exact *= damp
    relevance = max(0.3, min(1.0, (rel_sum / n) * 2.6))
    f_result *= relevance; f_leader *= relevance; f_depth *= relevance
    comp = {"f_result": f_result, "f_leader": f_leader, "f_title": f_title, "f_depth": f_depth,
            "f_spec": f_spec, "f_exact": f_exact,
            "x_top1_exact": math.log10(1 + best_exact), "x_leader_mag": math.log10(1 + max_rev)}
    raw = _POP_W["intercept"] + sum(_POP_W[k] * comp[k] for k in comp)
    return int(round(max(1, min(100, raw))))

def _toks(s):
    return [t for t in re.findall(r"[a-z][a-z']+", (s or "").lower()) if t not in _STOP and len(t) > 2]

def _bigrams(s):
    w = _toks(s); return [f"{a} {b}" for a, b in zip(w, w[1:])]
