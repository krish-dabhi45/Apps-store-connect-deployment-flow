#!/usr/bin/env python3
"""Flip the frozen nyxel deploy plan's products.base_territory IND -> USA.
The USD prices ($2.99/$4.99/$19.99) are valid US tiers; IND was a typo'd base.
Run once, then: asc-pipeline resume --job deploy:bz.nyxel.app:1.0.0:IOS
"""
import json, os, sqlite3, sys

JOB_ID = "deploy:bz.nyxel.app:1.0.0:IOS"

def db_path() -> str:
    p = os.environ.get("JOB_DB_PATH")
    if not p:
        for line in open(".env"):
            if line.startswith("JOB_DB_PATH="):
                p = line.split("=", 1)[1].strip()
    return p or "asc_jobs.db"

def main() -> int:
    path = db_path()
    c = sqlite3.connect(path)
    row = c.execute("select payload from jobs where id=?", (JOB_ID,)).fetchone()
    if row is None:
        sys.exit(f"no job {JOB_ID} in {path} — wrong DB (check JOB_DB_PATH / cwd)")
    payload = json.loads(row[0])
    prods = payload.get("plan", {}).get("products") or {}
    before = prods.get("base_territory")
    if before == "USA":
        print(f"already USA in {path}; nothing to do")
        return 0
    prods["base_territory"] = "USA"
    # Reset so the run rewinds and re-reconciles every phase idempotently.
    c.execute("update jobs set payload=?, status='PENDING', attempt_count=0, last_error=NULL where id=?",
              (json.dumps(payload), JOB_ID))
    c.commit()
    print(f"{path}: base_territory {before!r} -> 'USA' for {JOB_ID}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
