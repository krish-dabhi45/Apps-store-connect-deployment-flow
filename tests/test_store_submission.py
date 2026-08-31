"""_store_submission must write under APP_HOME, never relative to cwd — the bug
was a bare Path("output") that dropped the file next to the launch dir."""
import os
from types import SimpleNamespace

from asc_pipeline import __main__ as m


def test_stores_under_app_home_regardless_of_cwd(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(m, "APP_HOME", home)
    # run from a different dir to prove the write does not follow cwd
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.chdir(other)

    pi = SimpleNamespace(app=SimpleNamespace(bundle_id="ds.example.com",
                                             version_string="1.0.0"))
    out = m._store_submission({"listings": []}, pi)

    assert out == home / "output" / "ds.example.com-1.0.0.json"
    assert out.exists()
    assert not (other / "output").exists()  # nothing left in the launch dir
