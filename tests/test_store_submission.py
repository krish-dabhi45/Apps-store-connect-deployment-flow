"""_store_submission must write to config.OUTPUT_DIR (the repo's output/ folder),
never relative to cwd and never to the hidden ~/.asc-pipeline/output — the operator
opens the repo output/ folder, so that is where the file has to land."""
from types import SimpleNamespace

from asc_pipeline import __main__ as m


def test_stores_in_output_dir_regardless_of_cwd(tmp_path, monkeypatch):
    out_dir = tmp_path / "repo" / "output"
    monkeypatch.setattr(m, "OUTPUT_DIR", out_dir)
    # run from a different dir to prove the write does not follow cwd
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.chdir(other)

    pi = SimpleNamespace(app=SimpleNamespace(bundle_id="ds.example.com",
                                             version_string="1.0.0"))
    out = m._store_submission({"listings": []}, pi)

    assert out == out_dir / "ds.example.com-1.0.0.json"
    assert out.exists()
    assert not (other / "output").exists()   # nothing left in the launch dir


def test_writer_and_dashboard_reader_agree_on_the_path():
    """The whole bug class: the file is stored where the reader does not look.
    They must import the SAME OUTPUT_DIR, and it must be the repo's output/."""
    from asc_pipeline.config import OUTPUT_DIR
    from asc_pipeline.dashboard import server as dash
    assert m.OUTPUT_DIR is OUTPUT_DIR
    assert dash.OUTPUT_DIR is OUTPUT_DIR
    assert OUTPUT_DIR.name == "output"
    # anchored to the repo (contains the asc_pipeline package), not the home dir
    assert (OUTPUT_DIR.parent / "asc_pipeline").is_dir()


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))


def test_agent1_metadata_is_written_as_its_own_json(tmp_path, monkeypatch):
    """Agent-1's three fields, on their own, as JSON. They are in the submission
    too, mixed with Agent-2's and Agent-3's output; on their own they answer
    "what did the keyword research decide", and the name in this file is the name
    that goes onto the app record."""
    import json

    out_dir = tmp_path / "output"
    monkeypatch.setattr(m, "OUTPUT_DIR", out_dir)
    pi = SimpleNamespace(app=SimpleNamespace(bundle_id="bz.stride.app", version_string="1.4.0"))
    submission = {"listings": [{
        "locale": "en-US", "name": "Stride: Run Pace Coach",
        "subtitle": "Splits, cadence and route",
        "keywords": "marathon,interval,tempo,elevation,jog,heart,recovery,warmup",
        "description": "long body copy from Agent-2", "promotionalText": "promo"}]}

    m._store_submission(submission, pi)
    written = out_dir / "bz.stride.app-1.4.0.agent1.json"
    assert written.is_file()
    assert json.loads(written.read_text()) == {
        "name": "Stride: Run Pace Coach",
        "subtitle": "Splits, cadence and route",
        "keywords": "marathon,interval,tempo,elevation,jog,heart,recovery,warmup",
    }, "only Agent-1's three fields, in Apple's weight order"


def test_a_submission_with_no_listing_still_stores(tmp_path, monkeypatch, caplog):
    """The artifact is an extra beside the submission — it must never be the
    reason a manufactured run fails after the submission itself was written."""
    out_dir = tmp_path / "output"
    monkeypatch.setattr(m, "OUTPUT_DIR", out_dir)
    pi = SimpleNamespace(app=SimpleNamespace(bundle_id="ds.example.com", version_string="1.0.0"))
    out = m._store_submission({"listings": []}, pi)
    assert out.is_file()
    assert not (out_dir / "ds.example.com-1.0.0.agent1.json").exists()
