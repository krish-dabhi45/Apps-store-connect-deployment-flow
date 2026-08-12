"""Run every offline test file and report a single tally. No network, no secrets."""

import runpy
import sys
from pathlib import Path

here = Path(__file__).resolve().parent
files = sorted(p for p in here.glob("test_*.py"))
failed = []
for f in files:
    try:
        runpy.run_path(str(f), run_name="__main__")
    except SystemExit as e:
        if e.code:
            failed.append(f.name)
    except Exception as e:  # noqa: BLE001
        print(f"ERROR {f.name}: {type(e).__name__}: {e}")
        failed.append(f.name)

print("\n==============================")
print(f"{len(files) - len(failed)}/{len(files)} test files passed")
if failed:
    print("FAILED:", ", ".join(failed))
    sys.exit(1)
