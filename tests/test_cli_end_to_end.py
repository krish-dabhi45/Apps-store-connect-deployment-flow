"""The CLI paths that spend real money and touch Apple, driven end to end with
the LLM mocked at the transport.

These replace the coverage that went with the Perplexity test files: `run
--dry-run`, the `agent1` command, and the standalone runner were all exercised
there, and deleting a provider must not quietly delete the tests for the
entrypoints that survive it.
"""

import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.generation.llm.nvidia_client import NvidiaClient
from asc_pipeline.generation.llm.pool import KeyPool
from asc_pipeline.generation.prompts import AGENT2_CONTENT

REPO = Path(__file__).resolve().parents[1]

CONTENT = {
    "name": "Quill: Voice Note Studio",
    "subtitle": "Record, transcribe, export",
    "keywords": ("dictation,transcript,journal,lecture,interview,audio,speech,diary,"
                 "draft,podcast,minute"),
    "description": (
        "Quill turns the phone into a recorder that writes down what it hears. Start a "
        "note with one tap, keep talking while the screen is off, and read the transcript "
        "the moment you stop.\n\nFEATURES\n"
        "- Transcribes on the device, so a recording never leaves the handset\n"
        "- Search every word you have ever said, back to the first note\n"
        "- Trim a recording by dragging the waveform, without re-recording it\n"
        "- Export a note as text, or the audio as m4a, to anywhere that accepts a file\n"
        "- Marks a moment while you are still talking, so you can find it later\n\n"
        "Built for anyone who thinks out loud faster than they can type: students in a "
        "lecture, reporters in a doorway, drivers with an idea two exits from home. Every "
        "note stays on the handset until you send it somewhere yourself."),
    "promotionalText": ("Talk for a minute and read it back as text before you have put the "
                        "phone down, with nothing uploaded and no account to make first."),
    "whatsNew": "",
    "reviewNotes": "No account required. Transcription runs on device.",
    "ageRating": {},
}


def _nvidia(seen: list):
    """The real NvidiaClient on a mock streaming transport."""
    from asc_pipeline.validators.age_rating import default_age_rating

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        system = body["messages"][0]["content"]
        answer = ({**CONTENT, "ageRating": default_age_rating()}
                  if AGENT2_CONTENT[:40] in system else {"dataTypes": []})
        chunk = json.dumps({"choices": [{"delta": {"content": json.dumps(answer)}}]})
        return httpx.Response(200, content=f"data: {chunk}\n\ndata: [DONE]\n\n".encode())

    return NvidiaClient(KeyPool(["nvapi-test"], rpm=120), "https://integrate.api.nvidia.com/v1",
                        "test/model", transport=httpx.MockTransport(handler))


def _cfg():
    from asc_pipeline.config import Config

    return Config(asc_key_id="K", asc_issuer_id="I", asc_p8_path="k.p8",
                  nvidia_api_key="nvapi-test", nvidia_model="test/model")


def test_cli_dry_run_manufactures_and_shapes(tmp_path, monkeypatch, capsys):
    """`asc-pipeline run --dry-run`: manufacture + shape, no Apple contact. This
    is the call site that broke silently once before — _run passes max_attempts
    positionally, and the CLI is its only caller."""
    from asc_pipeline import __main__ as cli

    seen: list = []
    monkeypatch.setattr(cli, "build_nvidia_client", lambda cfg: _nvidia(seen))
    monkeypatch.setattr(cli, "OUTPUT_DIR", tmp_path)

    code = asyncio.run(cli._run(_cfg(), str(REPO / "examples/03-quill-notes.json"),
                                dry_run=True, submit=False, wait=False))
    assert code == cli.EXIT_OK
    out = json.loads(capsys.readouterr().out)
    listing = out["submission"]["listings"][0]
    assert listing["name"] == CONTENT["name"]
    assert listing["keywords"] and len(listing["keywords"].encode()) <= 100
    assert out["plan"], "shape_stage ran on the submission"

    # One provider, one model, and the two agents that call it.
    assert [c["model"] for c in seen] == ["test/model", "test/model"]
    assert sorted(c["temperature"] for c in seen) == [0.0, 0.7]

    # Both artifacts land in output/, and the ranked one holds only its three fields.
    stored = tmp_path / "bz.quill.app-1.0.0.json"
    ranked = tmp_path / "bz.quill.app-1.0.0.agent1.json"
    assert stored.is_file() and ranked.is_file()
    assert set(json.loads(ranked.read_text())) == {"name", "subtitle", "keywords"}


def test_cli_agent1_command_runs_the_repair_loop(monkeypatch, capsys):
    """`asc-pipeline agent1`: it once passed a temperature where max_attempts
    belongs, which made range() raise before any request went out."""
    from asc_pipeline import __main__ as cli

    seen: list = []
    monkeypatch.setattr(cli, "build_nvidia_client", lambda cfg: _nvidia(seen))
    answers = iter(["Quill", "voice notes that transcribe themselves",
                    "record, transcribe, export", "students", "plain",
                    "PRODUCTIVITY", "1.0.0"])
    monkeypatch.setattr(cli, "_ask", lambda label, default="": next(answers, default))

    assert asyncio.run(cli._agent1(_cfg())) == cli.EXIT_OK
    printed = capsys.readouterr().out
    assert CONTENT["name"] in printed and CONTENT["promotionalText"][:40] in printed
    assert len(seen) == 1 and seen[0]["model"] == "test/model"


def test_the_standalone_runner_still_works(monkeypatch, capsys):
    """agent1_listing.py: a paragraph in, the validated listing JSON out."""
    import agent1_listing as script

    seen: list = []
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test")
    monkeypatch.setattr(script, "NvidiaClient", lambda pool, url, model, **kw: _nvidia(seen))

    assert asyncio.run(script.main("A voice recorder that transcribes on device.")) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["name"] == CONTENT["name"]
    assert "A voice recorder" in seen[0]["messages"][1]["content"]


def test_the_standalone_runner_without_a_key_exits_2(monkeypatch):
    import agent1_listing as script

    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    assert asyncio.run(script.main("anything")) == 2
