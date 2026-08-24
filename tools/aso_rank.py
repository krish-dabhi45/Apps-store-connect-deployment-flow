#!/usr/bin/env python3
"""ONE COMMAND: app description in -> SERP-verified ranked keyword table out.

  python tools/aso_rank.py --desc "A private browser with AI that blocks ads"
  python tools/aso_rank.py --desc-file concept.txt
  echo "your description" | python tools/aso_rank.py
  python tools/aso_rank.py --desc "..." --seeds "ai browser,ad blocker"   # skip seed derivation
  python tools/aso_rank.py --desc "..." --country gb
  python tools/aso_rank.py --desc "..." --llm                             # LLM reads the description

This is the Agent-4 stage (asc_pipeline/generation/aso_keywords.py) run standalone
on a description, exactly as the manufacture graph runs it on Agent-1's output —
same engine, same seeds, same reverse-SERP verification, same scores. Nothing is
reimplemented here; the file is argument parsing and a table.
"""
import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from asc_pipeline.generation.aso_keywords import AsoEngine  # noqa: E402


def _llm_client():
    """The pipeline's own NVIDIA client, for --llm seed extraction. Returned open;
    the caller closes it."""
    from asc_pipeline.config import load_config
    from asc_pipeline.generation.llm.nvidia_client import NvidiaClient
    from asc_pipeline.generation.llm.pool import KeyPool
    cfg = load_config()
    keys = cfg.nvidia_keys_plain()
    if not keys:
        raise RuntimeError("no NVIDIA_API_KEYS configured")
    return NvidiaClient(KeyPool(keys), cfg.nvidia_base_url, cfg.nvidia_model)


async def _run(desc: str, seeds: list[str], cc: str, cap: int, use_llm: bool,
               concurrency: int, no_cache: bool):
    engine = AsoEngine(cap=cap, concurrency=concurrency, seed_llm=use_llm,
                       cache_ttl_seconds=0 if no_cache else 7 * 86400)
    llm = None
    try:
        if not seeds:
            if use_llm:
                try:
                    llm = _llm_client()
                except Exception as e:  # noqa: BLE001
                    print(f"(LLM unavailable — {e}; using the heuristic seeder)", file=sys.stderr)
            seeds = await engine.seeds_for(desc, cc, llm)
        if not seeds:
            return seeds, []
        print(f"seeds   : {', '.join(seeds)}")
        print(f"country : {cc.upper()}   (live SERP + reverse-SERP verify, "
              f"{concurrency} requests in flight)\n")
        return seeds, await engine.harvest_seeds(seeds, cc)
    finally:
        if llm is not None:
            await llm.aclose()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--desc", default="", help="app description text")
    ap.add_argument("--desc-file", default="", help="path to a file with the description")
    ap.add_argument("--seeds", default="", help="comma-separated seeds; skips seed derivation")
    ap.add_argument("--country", default="us")
    ap.add_argument("--cap", type=int, default=50, help="max candidates to reverse-SERP verify")
    ap.add_argument("--concurrency", type=int, default=8, help="simultaneous iTunes requests")
    ap.add_argument("--llm", action="store_true",
                    help="use the LLM for seed extraction (better on messy text, one extra call)")
    ap.add_argument("--no-cache", action="store_true", help="ignore the on-disk harvest cache")
    a = ap.parse_args()

    desc = (a.desc or (open(a.desc_file).read() if a.desc_file else "") or sys.stdin.read()).strip()
    if not desc:
        print('give a description: --desc "..."  |  --desc-file f.txt  |  piped stdin')
        return
    seeds = [s.strip() for s in a.seeds.split(",") if s.strip()]

    seeds, rows = asyncio.run(_run(desc, seeds, a.country, a.cap, a.llm, a.concurrency, a.no_cache))
    if not seeds:
        print('could not derive seeds from the description — pass --seeds "a,b,c"')
        return
    if not rows:
        print("no keywords survived reverse-SERP. Seeds too broad/narrow — try --seeds with tighter terms.")
        return

    def launch(r):
        if r["tier"] == "EASY":
            return "* LAUNCH"
        if r["tier"] == "MED" and r["difficulty"] < 60000:
            return "ok"
        return ""

    ndem = sum(1 for r in rows if r.get("src") == "demand")
    print(f"{len(rows)} SERP-VERIFIED ranking keywords  ({len(rows) - ndem} supply / {ndem} demand-side)")
    print("popularity = est. Apple search-popularity 1-100 (calibrated, no account) "
          "· difficulty = competition\n")
    hdr = "{:>2}  {:<30} {:<6} {:<7} {:>4} {:>6} {:>5} {:>11} {:<5} {:<8}"
    row = "{:>2}  {:<30} {:<6} {:<7} {:>4} {:>6} {:>5} {:>11,} {:<5} {:<8}"
    print(hdr.format("#", "keyword", "type", "source", "POP", "titles", "reach",
                     "difficulty", "tier", "launch"))
    print("-" * 96)
    for i, r in enumerate(rows, 1):
        print(row.format(i, r["kw"][:30], "phrase" if r["words"] > 1 else "word",
                         r.get("src", "supply"), r.get("popularity", 0), r["titles"], r["reach"],
                         r["difficulty"], r["tier"], launch(r)))
    print("-" * 96)
    ez = [r["kw"] for r in rows if r["tier"] == "EASY"]
    print(f"launch set (EASY, put the top one in the TITLE): "
          f"{', '.join(ez) if ez else '(none EASY — widen seeds)'}")


if __name__ == "__main__":
    main()
