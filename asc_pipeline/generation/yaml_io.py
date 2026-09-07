"""Agent output -> dict.

Agents emit JSON (per their system prompts). `parse_json` strips any ``` fences
and parses; it falls back to the YAML loader (a JSON superset) so a stray
unquoted value still parses rather than hard-failing. LLMs tend to wrap output in
```json fences — those are stripped.

Reasoning models are the other common shape: some stream their chain of thought
in the `delta.content` channel rather than `delta.reasoning_content`, so the raw
output is a wall of thinking prose with the real JSON only at the very end.
`_extract_json` recovers the answer from that, which turns a guaranteed
repair-loop failure into a first-attempt success.

Parsing is only half of it. `_clean` then scrubs the parsed VALUES via
`validators.semantic.scrub` — chat-template control tokens, `</think>` delimiters,
zero-width characters, literal `\\n` escapes, and the LLM typography (em-dashes,
smart quotes, ellipses) — so no agent hands artifacts to its validator, and nothing
that reaches Apple contains a character the model was never supposed to emit.
"""

from __future__ import annotations

import json

import yaml

from ..validators import semantic


class YamlParseError(ValueError):
    pass


def _clean(value, key: str | None = None):
    """Strip model artifacts from every string in the parsed structure.

    Runs on the way out of `parse_json`, so it covers every agent that answers
    in JSON — Agent-2 and the privacy mapper — instead of each validator re-doing it.
    The rules themselves live in validators/semantic.scrub, because the pre-push
    Output Validator has to assert the same thing (semantic.check_llm_noise) on
    values that were composed after parse time. One definition, both call sites.
    """
    if isinstance(value, dict):
        return {k: _clean(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v, key) for v in value]
    if not isinstance(value, str):
        return value
    return semantic.scrub(value, multiline=key in semantic.MULTILINE_FIELDS)


def parse_json(text: str) -> dict | list:
    stripped = _strip_fences(text)
    data: object
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        data = _extract_json(stripped)
        if data is None:
            try:
                data = yaml.safe_load(stripped)  # JSON is valid YAML; tolerate minor slips
            except yaml.YAMLError as e:
                raise YamlParseError(str(e)) from e
    if data is None:
        raise YamlParseError("empty output")
    if not isinstance(data, (dict, list)):
        raise YamlParseError(f"expected an object or list, got {type(data).__name__}")
    return _clean(data)


def _extract_json(text: str) -> dict | list | None:
    """Recover the JSON value embedded in surrounding prose.

    Every `{`/`[` is tried as a start offset with the real JSON decoder (so
    string and escape handling is exact, not a brace count), and the candidate
    spanning the most characters wins. Longest-span is what makes this pick the
    complete answer object rather than one of its nested children, and the final
    object rather than a fragment quoted mid-thought.
    """
    decoder = json.JSONDecoder()
    best: dict | list | None = None
    best_span = 0
    for i, ch in enumerate(text):
        if ch not in "{[":
            continue
        try:
            value, end = decoder.raw_decode(text, i)
        except ValueError:
            continue
        if isinstance(value, (dict, list)) and (end - i) > best_span:
            best, best_span = value, end - i
    return best


def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        lines = t.splitlines()
        lines = lines[1:]  # drop the opening ``` / ```yaml line
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        t = "\n".join(lines)
    return t
