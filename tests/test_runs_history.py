"""/api/runs must list the most RECENT runs, newest first.

Two bugs made today's deploys look missing from the dashboard history:
  1. the listing sorted by FILENAME, and a resume run's id is "resume-<stamp>"
     while a deploy's is a bare "<stamp>" — 'r' > '2', so every resume pinned
     itself above every deploy no matter how old, and pushed the day's real runs
     toward or past the 20-item window;
  2. RUNS_DIR followed the launch directory, so runs started from a dashboard
     launched outside ~/.asc-pipeline were written somewhere the history never
     read (covered by test_output_readback.py, same root cause).
"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.dashboard import server as s


def _meta(tmp, run_id, started_ts, started_at):
    (tmp / f"{run_id}-meta.json").write_text(json.dumps({
        "run_id": run_id, "pid": 1, "mode": "full", "bundle_id": "bz.app",
        "started_at": started_at, "started_ts": started_ts,
        "cmd": "python -m asc_pipeline run", "log": str(tmp / f"{run_id}.log"),
    }))


def _runs(tmp, monkeypatch):
    monkeypatch.setattr(s, "RUNS_DIR", tmp)
    return asyncio.run(s.api_runs())["runs"]


def test_old_resume_runs_do_not_outrank_todays_deploys(tmp_path, monkeypatch):
    """The exact reported symptom: history showed the 31st while the 1st's runs
    were live on disk. Filename order puts the resumes first; time order must not."""
    _meta(tmp_path, "resume-20260831-170949-276c45", 1788181789.0, "2026-08-31 17:09:49")
    _meta(tmp_path, "resume-20260831-152014-4e2944", 1788176414.0, "2026-08-31 15:20:14")
    _meta(tmp_path, "20260901-182800-cef015", 1788267480.0, "2026-09-01 18:28:00")
    _meta(tmp_path, "20260901-164502-0b5b4d", 1788262502.0, "2026-09-01 16:45:02")

    runs = _runs(tmp_path, monkeypatch)
    assert [r["run_id"] for r in runs] == [
        "20260901-182800-cef015",            # newest first, by clock
        "20260901-164502-0b5b4d",
        "resume-20260831-170949-276c45",
        "resume-20260831-152014-4e2944",
    ]
    # Guard the regression directly: filename order would invert this.
    assert runs[0]["started_at"].startswith("2026-09-01")

    by_name = sorted(p.name for p in tmp_path.glob("*-meta.json"))[::-1]
    assert by_name[0].startswith("resume-"), "fixture no longer reproduces the bug"


def test_window_keeps_the_newest_not_the_alphabetically_last(tmp_path, monkeypatch):
    """With more runs than the window, the ones shown must be the newest. Under
    the filename sort, enough stale resumes would hide every current run."""
    for i in range(s._RUNS_SHOWN + 5):
        _meta(tmp_path, f"resume-20260830-{i:06d}-old", 1_000_000.0 + i, "2026-08-30 00:00:00")
    _meta(tmp_path, "20260901-193337-c1a34e", 1788271417.0, "2026-09-01 19:33:37")

    runs = _runs(tmp_path, monkeypatch)
    assert len(runs) == s._RUNS_SHOWN
    assert runs[0]["run_id"] == "20260901-193337-c1a34e", \
        "the single newest run must survive the window"


def test_a_corrupt_meta_does_not_break_the_whole_history(tmp_path, monkeypatch):
    """Sorting by time reads every meta, so one half-written file must not 500
    the page and hide every good run behind it."""
    _meta(tmp_path, "20260901-182800-cef015", 1788267480.0, "2026-09-01 18:28:00")
    (tmp_path / "20260901-999999-truncated-meta.json").write_text('{"run_id": "tru')

    runs = _runs(tmp_path, monkeypatch)
    assert [r["run_id"] for r in runs] == ["20260901-182800-cef015"]


def test_history_reads_the_config_home_not_the_launch_dir():
    """RUNS_DIR must be anchored, or runs launched from a dashboard started
    elsewhere land where the history never looks."""
    assert s.RUNS_DIR == Path.home() / ".asc-pipeline" / "runs"


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
