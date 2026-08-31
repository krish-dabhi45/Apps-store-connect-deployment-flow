"""Agent-4: ASO Keyword Agent — Agent-1's description in, SERP-verified ranked
keywords out.

Runs INSIDE the manufacture graph, on a serial spur off Agent-1 (graph.py):
Agent-1 writes the description, this node turns it into the keyword universe the
Agent-4a writer packs into name/subtitle/keywords. Agent-2 and the Field
Normalizer keep their own START edges, so only this spur is sequential.

Pipeline: description -> seed phrases -> live App Store SERP + competitor
subtitles + alphabet-expanded autocomplete -> reverse-SERP verification ->
popularity/difficulty scoring. No Apple account, no stored numbers.

LATENCY. The reference implementation this replaced (serial urllib, 0.5s throttle)
was serial urllib behind a 0.5s global throttle: ~110s of wall clock, ~70s of it
in the 27-call-per-anchor autocomplete expansion alone. Manufacture is on the
critical path of every deploy, so that cost is not acceptable behind Agent-1.
Four things pay it down, in order of how much they save:

  1. Bounded-concurrency httpx instead of a serial throttle. The throttle existed
     to dodge iTunes 403s; a semaphore holds the same ceiling on requests in
     flight while overlapping their latency, so ~180 requests cost ~13 round
     trips instead of 180. Backoff is taken WHILE HOLDING the semaphore slot, so
     Apple pushing back shrinks real throughput instead of just adding sleeps.
  2. The two seed-only stages (niche SERP, autocomplete expansion) are gathered
     rather than run back to back — neither needs the other's output.
  3. A description-keyed disk cache. The key covers the description text, the
     country and every knob that changes the result, so a re-run of the same app
     — the common case while iterating on input.json — skips the LLM seed call
     and all HTTP and returns in single-digit milliseconds.
  4. A hard wall-clock deadline. Past it the harvest is abandoned and the run
     falls back to Agent-1's own keywords. A slow Apple endpoint can cost the
     deploy `aso_timeout_seconds`, never more.

Typical cold run lands around 10-15s; a cache hit is free.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import logging
import math
import re
import time
import urllib.parse
from pathlib import Path

import httpx

from .aso_score import _SF, _STOP, _bigrams, _popularity, _toks
from .prompts import ASO_SEEDS

log = logging.getLogger(__name__)

_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "Chrome/126 Safari/537.36")

# Grammatical/marketing filler that must never become a keyword anchor.
_FILLER = {"which", "comprises", "comprise", "compatible", "provides", "provide", "supports",
           "support", "friendly", "seamlessly", "seamless", "fingertips", "enjoy", "easy",
           "just", "most", "user", "simple", "simply", "using", "various", "different",
           "many", "multiple", "allows", "allow", "including", "include", "includes",
           "feature", "features", "offers", "offer", "available", "all", "one", "io",
           "access", "select", "selects", "great", "best", "perfect", "free", "ui", "us"}
# Third-party platform brands users append to real queries ("document scanner
# google"). App Review guideline 2.3.7 rejects metadata riding another company's
# trademark, and the niche-derived brand filter cannot catch these — they never
# sit in a niche app's brand position. Small and boring on purpose.
_MEGA_BRANDS = {"google", "apple", "microsoft", "adobe", "samsung", "amazon", "meta",
                "facebook", "instagram", "tiktok", "whatsapp", "youtube", "netflix",
                "spotify", "snapchat", "twitter", "chatgpt", "openai", "iphone", "ipad"}
# Short domain words worth keeping even though _toks drops anything under 3 chars.
_KEEP_SHORT = {"tv", "ai", "vr", "ar", "3d", "hd", "4k", "id", "qr", "pc", "dj", "fm", "gm"}
# App Store genre labels that appear in the subtitle slot of the serialized blob.
_GENRE_SUBS = {"health & fitness", "utilities", "productivity", "photo & video", "lifestyle",
               "games", "entertainment", "social networking", "education", "finance",
               "music", "travel", "business"}

_LETTERS = "abcdefghijklmnopqrstuvwxyz"

# Bumped when the harvest logic changes, so a week of cached runs from the old
# algorithm cannot keep serving its output after a fix lands.
_HARVEST_VERSION = 2


def _real_hits(term: str, hints: list[str]) -> int:
    """Hints that START with the typed term. Apple returns ~10 hints for almost
    any string — it substring-matches app names in any word order — so counting
    all hints passes everything: 'tracker habit' and 'habit tracker' both get 10.
    Only completions that extend the typed prefix prove the term is a real query.
    Measured live (prefix-hint counts): habit 9, photo editor 9, daily habit 4,
    track water 3 — vs smart reminders 0, routines habit 0, editor photo 1."""
    t = term.lower().strip()
    return sum(1 for h in hints if h.lower().startswith(t))


# A title slot is worth more to a 2-word phrase than to either a generic single
# word or a narrow 3-word tail: the phrase ranks for itself AND for its words,
# while Apple already combines the name with the subtitle and keyword field.
_WORD_COUNT_WEIGHT = {1: 0.85, 2: 1.15, 3: 0.95}


def opportunity(popularity: int, difficulty: int, words: int) -> float:
    """Reward per unit of competition — the number the title slot should be picked
    on, and the one thing raw popularity and Apple's difficulty tier each get wrong
    on their own.

    Popularity alone sends the title to `browsing` (pop 66) in a niche where the
    top three results have ~1M ratings each and a new app cannot place. Tier alone
    sends it to whatever happens to be EASY — on a live harvest that was
    `desktop web browser` (pop 36) for an app that is a private AI browser, tied
    with `private ai rewriter` and broken arbitrarily by the model.

    Difficulty is competitor review volume, which spans six orders of magnitude, so
    it enters as log10 — the gap between 500 and 50,000 competitors matters, the gap
    between 800,000 and 900,000 does not.
    """
    base = popularity / (1.0 + math.log10(1 + max(difficulty, 0)))
    return round(base * _WORD_COUNT_WEIGHT.get(words, 0.8), 2)


def _brand_token(track_name: str) -> str:
    """The brand word of an App Store title. Names are almost always
    "Brand: positioning copy" or "Brand - positioning copy", so the brand is the
    first word before the separator, stripped of punctuation — 'Opera: AI browser
    with VPN' -> 'opera', not 'opera:'."""
    head = re.split(r"[:\-–—|,]", track_name or "", 1)[0].strip()
    first = head.split()[0].lower() if head.split() else ""
    return re.sub(r"[^a-z0-9]", "", first)


def country_from_locale(locale: str) -> str:
    """'en-US' -> 'us'. Falls back to 'us' for a bare 'en' or an unknown storefront,
    because _SF has no entry to search against otherwise."""
    tail = (locale or "").replace("_", "-").split("-")[-1].lower()
    return tail if tail in _SF else "us"


class AsoEngine:
    """Stateless config + one harvest per call. Holds no open sockets between
    calls: each `keywords()` opens and closes its own httpx client, so there is
    no lifecycle to plumb through the graph and no pool to leak if a run halts.
    """

    def __init__(self, *, concurrency: int = 8, timeout_seconds: float = 45.0,
                 cap: int = 48, apps_per_seed: int = 12, anchors: int = 3,
                 subtitle_apps: int = 10, seed_llm: bool = False,
                 cache_dir: str | Path = "output/aso/cache",
                 cache_ttl_seconds: float = 7 * 86400,
                 request_timeout: float = 12.0,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.concurrency = max(1, concurrency)
        self.timeout_seconds = timeout_seconds
        self.cap = cap
        self.apps_per_seed = apps_per_seed
        self.anchors = anchors
        self.subtitle_apps = subtitle_apps
        self.seed_llm = seed_llm
        if seed_llm:
            # Measured on stepfun-ai/step-3.7-flash: 164s and 594s for the two
            # manufacture generations in one run. The seed call is a third one, and
            # it lands on manufacture's critical path in full.
            log.warning("agent4_aso: seed_llm is on — this adds ONE full LLM generation "
                        "(minutes on a reasoning model) before any App Store request. "
                        "The heuristic seeder costs ~1-2s and is autocomplete-validated.")
        self.cache_dir = Path(cache_dir)
        self.cache_ttl_seconds = cache_ttl_seconds
        self.request_timeout = request_timeout
        self._transport = transport

    # ---- public entrypoint ------------------------------------------------

    async def keywords(self, description: str, locale: str = "en-US", llm=None) -> list[dict]:
        """Ranked rows: kw, words, titles, reach, difficulty, src, popularity, tier.
        Returns [] on cache-miss failure, timeout, or an empty harvest — every
        caller treats [] as 'keep Agent-1's keywords', never as a halt."""
        description = (description or "").strip()
        if not description:
            return []
        cc = country_from_locale(locale)
        cached = self._cache_read(description, cc)
        if cached is not None:
            log.info("agent4_aso: cache hit (%d keywords), 0 requests", len(cached))
            return cached
        start = time.monotonic()
        try:
            rows = await self._run(description, cc, llm)
        except asyncio.TimeoutError:
            log.warning("agent4_aso: SERP harvest exceeded the %.1fs deadline — falling back "
                        "to Agent-1 keywords", self.timeout_seconds)
            return []
        except Exception as e:  # noqa: BLE001 — ASO is an optimizer, never a halt reason
            log.warning("agent4_aso: harvest failed (%s: %s) — falling back to "
                        "Agent-1 keywords", type(e).__name__, e)
            return []
        log.info("agent4_aso: %d verified keywords in %.1fs", len(rows), time.monotonic() - start)
        if rows:
            self._cache_write(description, cc, rows)
        return rows

    # ---- cache ------------------------------------------------------------

    def _cache_key(self, description: str, cc: str) -> str:
        # Every knob that changes the result is in the key, so tuning cap or
        # anchors invalidates old entries instead of silently serving them.
        payload = json.dumps([_HARVEST_VERSION, description, cc, self.cap, self.apps_per_seed,
                              self.anchors, self.subtitle_apps, self.seed_llm],
                             sort_keys=True)
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:20]

    def _cache_path(self, description: str, cc: str) -> Path:
        return self.cache_dir / f"{self._cache_key(description, cc)}.json"

    def _cache_read(self, description: str, cc: str) -> list[dict] | None:
        try:
            blob = json.loads(self._cache_path(description, cc).read_text())
        except (OSError, ValueError):
            return None
        if time.time() - blob.get("ts", 0) > self.cache_ttl_seconds:
            return None
        rows = blob.get("verified")
        return rows if isinstance(rows, list) and rows else None

    def _cache_write(self, description: str, cc: str, rows: list[dict]) -> None:
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self._cache_path(description, cc).write_text(
                json.dumps({"ts": time.time(), "cc": cc, "verified": rows}, ensure_ascii=False))
        except OSError as e:
            log.debug("agent4_aso: cache write skipped (%s)", e)

    # ---- HTTP -------------------------------------------------------------

    async def _get(self, http: httpx.AsyncClient, url: str,
                   headers: dict | None = None, tries: int = 2) -> bytes:
        """One bounded-concurrency GET. Backoff is taken while STILL HOLDING the
        semaphore slot: when Apple starts 403/429-ing, real throughput drops
        instead of the retries piling on top of the requests that caused them."""
        async with self._sem:
            for i in range(tries):
                try:
                    r = await http.get(url, headers={"User-Agent": _UA, **(headers or {})})
                    if r.status_code == 200:
                        return r.content
                    if r.status_code in (403, 429, 500, 502, 503):
                        await asyncio.sleep(0.7 * (i + 1))
                        continue
                    return b""
                except httpx.HTTPError:
                    await asyncio.sleep(0.4 * (i + 1))
            return b""

    async def _autocomplete(self, http, term: str, sf: str) -> list[str]:
        url = ("https://search.itunes.apple.com/WebObjects/MZSearchHints.woa/wa/hints"
               "?clientApplication=Software&term=" + urllib.parse.quote(term))
        xml = (await self._get(http, url, {"X-Apple-Store-Front": f"{sf},29"})).decode("utf-8", "ignore")
        return [t for t in re.findall(r"<string>(.*?)</string>", xml)
                if "://" not in t and t.lower() != "suggestions"]

    async def _search(self, http, term: str, cc: str, limit: int = 10) -> list[dict]:
        url = ("https://itunes.apple.com/search?media=software&entity=software"
               f"&country={cc}&limit={limit}&term=" + urllib.parse.quote(term))
        try:
            return json.loads(await self._get(http, url)).get("results", [])
        except (ValueError, AttributeError):
            return []

    async def _subtitle(self, http, app_url: str) -> str:
        """Competitor SUBTITLE — Apple's second-heaviest keyword field, absent from
        itunes/lookup, so it comes from the product page's serialized blob."""
        if not app_url:
            return ""
        html = (await self._get(http, app_url)).decode("utf-8", "ignore")
        m = re.search(r'id="serialized-server-data"[^>]*>(.*?)</script>', html, re.S)
        if not m:
            return ""
        for s in re.findall(r'"subtitle"\s*:\s*"([^"]{1,30})"', m.group(1)):
            if s.lower() not in _GENRE_SUBS:
                return s
        return ""

    # ---- seeds ------------------------------------------------------------

    async def _validated(self, http, phrases: list[str], sf: str, min_hints: int) -> list[str]:
        """Keep only phrases Apple autocompletes as a real query. All checked in
        one gather — serially this was one round trip per phrase."""
        phrases = list(dict.fromkeys(p for p in phrases if p))
        hits = await asyncio.gather(*(self._autocomplete(http, p, sf) for p in phrases))
        return [p for p, h in zip(phrases, hits) if _real_hits(p, h) >= min_hints]

    async def _seed_phrases_llm(self, desc: str, llm) -> list[str]:
        """The graph's OWN LLMClient reads the description and names the search
        phrases — it handles typos ('all-io-one'), compounds ('smartTV' -> 'smart
        tv') and word sense ('remote' = tv remote, not remote desktop) that the
        regex seeder cannot. Reusing the injected client matters twice over: it
        shares the KeyPool's rate limiting, and it does not call asyncio.run(),
        which raises inside the already-running graph loop.

        Pure LLM, no HTTP: the caller runs this OUTSIDE the ASO deadline (a
        generation takes minutes on a reasoning model) and everything after it
        inside. The returned phrases are unvalidated — autocomplete filters them."""
        raw = await llm.generate(ASO_SEEDS, f"App description:\n{desc}\n\nJSON array of search phrases:",
                                 temperature=0.2)
        m = re.search(r"\[.*\]", raw, re.S)
        if not m:
            return []
        try:
            phrases = json.loads(m.group(0))
        except ValueError:
            return []
        return [p.strip().lower() for p in phrases if isinstance(p, str) and p.strip()]

    async def _seeds_heuristic(self, http, desc: str, sf: str, k: int = 8) -> list[str]:
        """Offline fallback: build candidates from the description's own content
        words, then keep only the ones Apple autocompletes as a real category. Word
        sense comes from that validation, not from grammar.

        Single words AND 2-word pairs are candidates. The app's defining term is
        very often ONE word ("uncrop", "outpaint", "browser") — excluding single
        words meant that term could never seed, and the seeder fell back to noise
        pairs. Single words validate through the same autocomplete gate as pairs.

        LIMIT: this only ever emits words the description literally contains. When
        the market's vocabulary differs from the copy — the description says
        "extend/uncrop" but users search "expand/outpaint" — no recombination
        reaches those terms. That gap is what the LLM seeder (ASO_SEED_LLM=1)
        exists to close; the heuristic cannot, by construction.
        """
        toks = [t for t in re.findall(r"[a-z][a-z']*", desc.lower())
                if t not in _STOP and t not in _FILLER and (len(t) >= 3 or t in _KEEP_SHORT)]
        heads = [w for w, _ in collections.Counter(toks).most_common(16)]
        cands = set(heads[:8])                 # single-word candidates — the core term is often one word
        for b, _ in collections.Counter(_bigrams(desc)).most_common(16):
            if all(w not in _FILLER and len(w) >= 3 for w in b.split()):
                cands.add(b)
        top = heads[:6]
        for a in top[:3]:
            for b in top:
                if a != b:
                    cands.add(f"{a} {b}")
                    cands.add(f"{b} {a}")
        cands = list(cands)
        hits = await asyncio.gather(*(self._autocomplete(http, p, sf) for p in cands))
        # Prefix hits, not total hits: total is ~10 for anything, so the old >=5
        # gate let inverted pairs through ("tracker habit", "streaks habit") and
        # they went on to waste seed slots and alphabet-expansion anchors.
        scored = [(p, n) for p, h in zip(cands, hits) if (n := _real_hits(p, h)) >= 2]
        if not scored:
            return list(dict.fromkeys(heads[:3]))[:k]
        cnt = dict(scored)
        top_head = heads[0] if heads else ""
        desc_bg = set(_bigrams(desc))

        def natural(p: str) -> bool:      # 'tv remote' reads naturally; 'remote tv' does not
            w = p.split()
            return (p in desc_bg) or (len(w) == 2 and w[-1] == top_head)

        best: dict[frozenset, tuple[str, tuple]] = {}
        for p, n in scored:
            key = frozenset(p.split())
            rank = (1 if natural(p) else 0, n)
            if key not in best or rank > best[key][1]:
                best[key] = (p, rank)
        uniq = [v[0] for v in best.values()]
        uniq.sort(key=lambda p: (0 if natural(p) else 1, -cnt.get(p, 0)))
        return uniq[:k]

    # ---- harvest ----------------------------------------------------------

    async def _expand(self, http, seeds: list[str], sf: str) -> collections.Counter:
        """DEMAND side: alphabet-expand the top seed PHRASES into the long-tail
        users actually type. Expanding the phrase keeps word sense — 'tv remote s'
        gives samsung tv remote, where bare 'remote' gives remote desktop.

        This is the single biggest request block (anchors x 27). Serially it was
        ~70s; gathered behind the semaphore it is ~27 round trips."""
        terms = []
        for s in seeds[:self.anchors]:
            terms.append(s)
            terms += [f"{s} {L}" for L in _LETTERS]
        results = await asyncio.gather(*(self._autocomplete(http, t, sf) for t in terms))
        seedset = {s.lower() for s in seeds}
        pool = collections.Counter()
        for hits in results:                       # frequency = how many prefixes surface it
            for t in hits:
                tl = t.lower()
                # Plain-word queries only: a hint carrying punctuation is an app
                # NAME ("paper scanner ++", "habit tracker - habitai"), not a query.
                if (tl not in seedset and len(t.split()) <= 3
                        and re.fullmatch(r"[a-z0-9' ]+", tl) and " by " not in tl):
                    pool[tl] += 1
        return pool

    async def _niche(self, http, seeds: list[str], cc: str) -> dict:
        """SUPPLY side: the competitor set the seeds actually return. One search
        per seed, all in flight together."""
        pages = await asyncio.gather(
            *(self._search(http, s, cc, self.apps_per_seed) for s in seeds))
        niche: dict = {}
        for results in pages:
            for rank, app in enumerate(results):
                niche.setdefault(app["trackId"], {"name": app["trackName"],
                                                  "desc": app.get("description", ""),
                                                  "best": rank, "url": app.get("trackViewUrl", ""),
                                                  "genre": app.get("primaryGenreName", "")})
        return niche

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self._transport,
            limits=httpx.Limits(max_connections=self.concurrency,
                                max_keepalive_connections=self.concurrency),
            timeout=self.request_timeout, follow_redirects=True)

    async def _llm_phrases(self, desc: str, llm) -> list[str]:
        """The one step held outside the ASO deadline, and the only one that is not
        an App Store request. A failure here is never fatal — the heuristic seeder
        takes over."""
        if not (self.seed_llm and llm is not None):
            return []
        try:
            return await self._seed_phrases_llm(desc, llm)
        except Exception as e:  # noqa: BLE001 — seeding must never halt manufacture
            log.warning("agent4_aso: LLM seeding failed (%s) — using the heuristic seeder", e)
            return []

    async def _seeds(self, http, desc: str, sf: str, phrases: list[str]) -> list[str]:
        """LLM phrases if any of them are real Apple queries, else the heuristic
        seeder. Both paths end in autocomplete validation, which is what actually
        settles word sense."""
        if phrases:
            # 2, not 3: real two-word queries can sit at 3-4 prefix hits live
            # ("track water" 3, "daily habit" 4), while junk sits at 0-1.
            seeds = (await self._validated(http, phrases, sf, min_hints=2))[:10]
            if seeds:
                return seeds
            log.warning("agent4_aso: no LLM phrase survived autocomplete — using the "
                        "heuristic seeder")
        return await self._seeds_heuristic(http, desc, sf)

    async def _run(self, desc: str, cc: str, llm) -> list[dict]:
        sf = _SF.get(cc, "143441")
        # ONE LLM call, outside the deadline. Everything below is App Store HTTP and
        # runs inside it. Wrapping the generation too made a 45s ASO budget police a
        # 164-594s reasoning-model call, so the spur timed out on every single run
        # and silently produced nothing — caught only by an end-to-end dry run.
        phrases = await self._llm_phrases(desc, llm)
        async with self._client() as http:
            self._sem = asyncio.Semaphore(self.concurrency)
            return await asyncio.wait_for(self._run_http(http, desc, cc, sf, phrases),
                                          self.timeout_seconds)

    async def _run_http(self, http, desc: str, cc: str, sf: str, phrases: list[str]) -> list[dict]:
        """Every App Store request the harvest makes, under one deadline."""
        seeds = await self._seeds(http, desc, sf, phrases)
        if not seeds:
            log.warning("agent4_aso: no seed phrase survived autocomplete validation")
            return []
        log.info("agent4_aso: seeds %s (cc=%s)", seeds, cc)
        safe = set(_toks(desc)) | {w for s in seeds for w in s.split()}
        return await self._harvest(http, seeds, cc, sf, safe)

    async def seeds_for(self, description: str, cc: str = "us", llm=None) -> list[str]:
        """Description -> autocomplete-validated seed phrases, without harvesting.
        Exposed for tools/aso_rank.py so the CLI and the graph derive seeds the
        same way. Same split: the LLM call is outside the deadline, the App Store
        validation inside it."""
        phrases = await self._llm_phrases(description, llm)
        async with self._client() as http:
            self._sem = asyncio.Semaphore(self.concurrency)
            return await asyncio.wait_for(
                self._seeds(http, description, _SF.get(cc, "143441"), phrases),
                self.timeout_seconds)

    async def harvest_seeds(self, seeds: list[str], cc: str = "us") -> list[dict]:
        """Same harvest from EXPLICIT seeds, skipping the description->seeds step.
        This is the entrypoint tools/aso_rank.py uses,
        so the concurrent network layer has exactly one implementation."""
        async with self._client() as http:
            self._sem = asyncio.Semaphore(self.concurrency)
            return await asyncio.wait_for(
                self._harvest(http, seeds, cc, _SF.get(cc, "143441"),
                              {w for s in seeds for w in s.split()}), self.timeout_seconds)

    async def _harvest(self, http, seeds: list[str], cc: str, sf: str,
                       safe: set[str]) -> list[dict]:
        # Both stages need only the seeds, so they overlap instead of queueing.
        niche, auto_freq = await asyncio.gather(
            self._niche(http, seeds, cc), self._expand(http, seeds, sf))
        if not niche:
            log.warning("agent4_aso: seeds returned no competitor apps")
            return []

        title_use, body_use, phrase_use, sub_use = (collections.Counter() for _ in range(4))
        for a in niche.values():
            for t in set(_toks(a["name"])):
                title_use[t] += 1
            for t in set(_toks(a["desc"][:600])):
                body_use[t] += 1
            for p in set(_bigrams(a["name"] + ". " + a["desc"][:300])):
                phrase_use[p] += 1

        top = sorted(niche.values(), key=lambda x: x["best"])[:self.subtitle_apps]
        for st in await asyncio.gather(*(self._subtitle(http, a["url"]) for a in top)):
            for t in set(_toks(st)):
                sub_use[t] += 1                   # subtitle words weigh like title words
            for p in set(_bigrams(st)):
                phrase_use[p] += 1

        supply: dict[str, int] = {}
        for t, n in title_use.items():
            supply[t] = supply.get(t, 0) + n * 3
        for t, n in sub_use.items():
            supply[t] = supply.get(t, 0) + n * 3
        for p, n in phrase_use.items():
            if n >= 2:
                supply[p] = supply.get(p, 0) + n * 2
        for t, n in body_use.items():
            if n >= 3:
                supply[t] = supply.get(t, 0) + n
        demand = {a: 2 + n for a, n in auto_freq.items()}

        # Ranking on someone else's trademark is a takedown risk, not a strategy, so
        # any candidate carrying a word that sits in a competitor's BRAND position is
        # dropped before it can reach the writer. This has to run on BOTH doors, not
        # just the autocomplete one: competitor titles are the supply side's
        # heaviest-weighted source, so a brand like "Zylo" enters as a top supply
        # candidate at least as easily as it enters as an "zylo browser vpn" query.
        # Words of our own description or seeds are never treated as someone's brand
        # — "Private Browser Pro" must not cost us the word "private". And a word in
        # brand position is only a brand if NO other niche title uses it elsewhere:
        # "Scanner App: PDF Docs" leads with "scanner", but a dozen other apps carry
        # "scanner" mid-title, so it is the niche's head word, not a trademark —
        # treating it as one silently blacklisted "document scanner" for a scanner
        # app. A real brand ("Zylo") appears in exactly the titles it leads.
        brand_leads = collections.Counter(
            b for b in (_brand_token(a["name"]) for a in niche.values()) if b)
        brands = ({b for b in brand_leads if title_use.get(b, 0) <= brand_leads[b]} - safe
                  ) | _MEGA_BRANDS
        # Everything the niche or the app itself actually says. Supply candidates come
        # from here by construction; demand candidates are checked against it below.
        vocab = set(title_use) | set(sub_use) | set(body_use) | safe

        def _keep(term: str) -> bool:
            words = {w.lower() for w in term.split()}
            # Ranking on someone else's trademark is a takedown risk, not a strategy.
            # Checked on BOTH doors: competitor titles are the supply side's
            # heaviest-weighted source, so a brand enters as a top supply candidate at
            # least as easily as it enters as an autocomplete query. Words of our own
            # description or seeds are never treated as someone's brand — "Private
            # Browser Pro" must not cost us the word "private".
            if brands & words:
                return False
            # Alphabet expansion asks Apple for "private browser a".."private browser z",
            # so it returns real queries ("private browser vpn", "private browser
            # incognito") mixed with noise ("private browser dip", "private browser
            # deluxe"). Reverse-SERP cannot tell them apart — both return the same niche
            # apps, because the first two words dominate the search. The modifier word is
            # what separates them: a real one is vocabulary this niche or this app
            # actually uses. Words of 1-2 chars are never discriminating, so they pass.
            return all(w in vocab for w in words if len(w) > 2)

        # Both doors get guaranteed slots, or supply-side title words hog the cap.
        # Gating HERE rather than after verification also drops the wasted reverse-SERP
        # search each junk candidate would have cost.
        half = max(1, int(self.cap * 0.6))
        cands = list(dict.fromkeys(
            [k for k, _ in sorted(supply.items(), key=lambda x: -x[1]) if _keep(k)][:half]
            + [k for k, _ in sorted(demand.items(), key=lambda x: -x[1]) if _keep(k)][:half]))
        # The niche's home categories. A candidate whose OWN results sit in a
        # different category is a polysemy leak, not a keyword: seed "bike"
        # returns bike-RACING games, so "bike race"/"bike life" enter as top
        # candidates for a fitness app. Measured on Strava (4/12 shipped words were
        # Games) and PhotoRoom (1/12 was an empty-SERP "screen"); filtering on this
        # dropped exactly those and zero on-niche words. Every genre holding >=20%
        # of the niche counts as home, not just the single majority: scanner apps
        # straddle Business/Productivity/Utilities, and majority-only matching
        # collapsed that harvest to 3 keywords. A leak genre stays a sliver of the
        # niche, so the 20% floor still drops it. Empty when there is no genre data
        # (offline tests / mocks), which disables the filter.
        genre_counts = collections.Counter(g for a in niche.values() if (g := a.get("genre")))
        floor = max(1, sum(genre_counts.values()) * 0.2)
        target_genres = {g for g, n in genre_counts.items() if n >= floor}
        return await self._verify(http, cands, set(demand), set(niche), title_use, cc, target_genres)

    async def _verify(self, http, cands: list[str], demand_set: set, niche_ids: set,
                      title_use: collections.Counter, cc: str,
                      target_genres: set[str] = frozenset()) -> list[dict]:
        """Reverse-SERP: search each candidate back and keep only the ones that
        actually surface this niche. One search per candidate, all concurrent —
        serially this was cap x (throttle + latency)."""
        pages = await asyncio.gather(*(self._search(http, kw, cc) for kw in cands))
        verified = []
        for kw, res in zip(cands, pages):
            overlap = len({a["trackId"] for a in res} & niche_ids)
            is_demand = kw in demand_set
            # Supply words must surface >=2 niche apps (proof they rank); demand
            # queries are already real searches, so >=1 (topical relevance) is enough.
            if not (overlap >= 2 or (is_demand and overlap >= 1)):
                continue
            # Category-coherence: drop candidates whose own SERP is dominated by a
            # category OUTSIDE the niche's home set (the polysemy leak above).
            # Skipped when we have no genre signal on either side, so it never
            # over-filters.
            cand_genre = collections.Counter(
                g for a in res if (g := a.get("primaryGenreName"))).most_common(1)
            cand_genre = cand_genre[0][0] if cand_genre else ""
            if target_genres and cand_genre and cand_genre not in target_genres:
                continue
            diff = sum(a.get("userRatingCount", 0) for a in res[:3]) // max(len(res[:3]), 1)
            # A supply term whose SERP winners have ~no ratings is a stuffed
            # micro-query: shovel apps rank on it because they crammed it into
            # their titles, and nobody wins installs there because nobody types
            # it. Live: "smart reminders" (top-3 ratings 3/0/0) ranked #1 for a
            # habit tracker on est. popularity 41. Its near-zero difficulty is a
            # no-demand signal, not an opportunity. Demand terms are exempt —
            # autocomplete proves users type them, so an empty SERP there is the
            # launch jackpot, not noise.
            if not is_demand and diff < 100:
                continue
            words = len(kw.split())
            pop = _popularity(res, kw) or 0
            verified.append(dict(kw=kw, words=words,
                                 titles=sum(title_use[w] for w in kw.split()),
                                 reach=overlap, difficulty=diff,
                                 src="demand" if is_demand else "supply",
                                 popularity=pop,
                                 opportunity=opportunity(pop, diff, words),
                                 tier="EASY" if diff < 20000 else "MED" if diff < 200000 else "HARD"))
        # Ranked on opportunity, not raw popularity: the writer reads this table top
        # down, and the top of it is what lands in Apple's heaviest-weighted field.
        verified.sort(key=lambda r: (-r["opportunity"], -r["popularity"], r["difficulty"]))
        return verified


def make_agent4_aso(engine: AsoEngine | None, llm=None):
    """Graph node. `engine=None` makes it a no-op passthrough, which is what keeps
    every offline test and every ASO_ENABLED=0 run on exactly the old code path
    and the old wall clock."""
    async def node(state: "ManufactureState") -> dict:  # noqa: F821
        if engine is None:
            return {}
        description = (state.get("content") or {}).get("description", "")
        if not description:
            return {}                                  # Agent-1 failed; its Finding already halts
        rows = await engine.keywords(description, state["concept"].get("locale", "en-US"), llm)
        return {"aso": rows}
    return node
