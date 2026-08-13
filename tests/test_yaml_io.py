"""Offline tests for agent-output parsing (generation/yaml_io.py).

The load-bearing case is the reasoning model: stepfun-ai/step-3.7-flash streams
its chain of thought in `delta.content` rather than `delta.reasoning_content`, so
the raw output is ~22KB of thinking prose with the real JSON only at the end.
Before extraction existed, every Agent-1 call failed to parse and exhausted the
repair loop (3 attempts x ~2min) before halting the whole pipeline.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.generation.yaml_io import YamlParseError, parse_json

ANSWER = {"name": "Wi-Fi Signal & Speed Test", "subtitle": "Fix home Wi-Fi signal & speed",
          "keywords": "analyzer,router,speedtest", "ageRating": {"gambling": False}}


def test_plain_json_parses():
    assert parse_json(json.dumps(ANSWER)) == ANSWER


def test_fenced_json_parses():
    assert parse_json("```json\n" + json.dumps(ANSWER) + "\n```") == ANSWER


def test_reasoning_prose_then_json_is_recovered():
    """The real failure: thinking prose in the content channel, JSON at the end."""
    raw = ('Got it, let\'s tackle this step by step. First, the name. Wait, the app '
           'is a Wi-Fi utility, right? "Wi-Fi Signal & Speed Test"? Wait, count '
           'characters. Hmm, let me reconsider the subtitle.\n\n' + json.dumps(ANSWER))
    assert parse_json(raw) == ANSWER


def test_nested_object_is_not_mistaken_for_the_answer():
    """Longest-span wins, so the answer object beats its own nested children."""
    raw = "thinking...\n" + json.dumps(ANSWER)
    got = parse_json(raw)
    assert got == ANSWER
    assert got != ANSWER["ageRating"]   # the nested dict must not win
    assert "name" in got


def test_fragment_quoted_mid_thought_loses_to_the_final_answer():
    """A partial object mentioned while thinking must not beat the real answer."""
    raw = ('Maybe {"name": "Draft"} — no, too short. Let me write the full object.\n'
           + json.dumps(ANSWER))
    assert parse_json(raw) == ANSWER


def test_trailing_prose_after_json_is_tolerated():
    raw = json.dumps(ANSWER) + "\n\nThat should satisfy every limit."
    assert parse_json(raw) == ANSWER


def test_pure_prose_still_raises():
    try:
        parse_json("I could not produce an answer for this request.")
        assert False, "expected YamlParseError"
    except YamlParseError:
        pass


def test_empty_output_raises():
    try:
        parse_json("")
        assert False, "expected YamlParseError"
    except YamlParseError:
        pass


def test_list_output_is_allowed():
    assert parse_json('[{"dataType": "email"}]') == [{"dataType": "email"}]


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")
