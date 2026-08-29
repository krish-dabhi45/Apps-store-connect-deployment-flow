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

Parsing is only half of it. `_clean` then scrubs the parsed VALUES — chat-template
control tokens, `</think>` delimiters, zero-width characters, stray newlines — so
no agent hands artifacts to its validator, and nothing that reaches Apple contains
a token the model was never supposed to emit.
"""

from __future__ import annotations

import json
import re

import yaml


class YamlParseError(ValueError):
    pass


# Junk that survives inside the parsed VALUES, not around them — `_extract_json`
# recovers the object from surrounding prose, but whatever the model wrote inside
# a string is handed to the validator as-is. A chat template's own control tokens
# routinely land there, and on a reasoning model so do the think delimiters.
# Every one of them is a character Apple would publish verbatim, and each one
# also spends the 30-char name/subtitle budget — a stray "<|im_end|>" is 10 of
# the 30, enough to fail check_char_limit and pay a full regeneration.
_JUNK = re.compile(
    r"<\|[^|>]{0,64}\|>"                          # <|im_end|>, <|eot_id|>, <|endoftext|>
    r"|</?(?:think|thinking|reasoning|answer|response)>"  # reasoning delimiters
    r"|[\u200b-\u200f\u202a-\u202e\u2028\u2029\ufeff]"         # zero-width, bidi marks, BOM, LS/PS
    r"|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"          # C0 controls, keeping \t \n \r
)
# Models double-escape under structured output, so a line break arrives as the
# two characters \ and n inside an already-parsed string. Apple prints that
# literally. Turn it back into the break the model meant.
# ponytail: this also rewrites a literal backslash-n inside prose, so a
# Windows path would be mangled. No App Store metadata field carries one;
# make it per-field opt-in if that ever changes.
_ESCAPED_NL = re.compile(r"\\r\\n|\\n|\\r")
# Apple's only genuinely multi-line metadata. Everything else — name, subtitle,
# keywords, promotionalText, titleSuffix, every enum and date — is one line, so a
# newline in it is model noise, never intent. Listing the exceptions rather than
# the rule means a new single-line field is clean by default.
_MULTILINE = frozenset({"description", "whatsNew", "reviewNotes"})


def _clean(value, key: str | None = None):
    """Strip model artifacts from every string in the parsed structure.

    Runs on the way out of `parse_json`, so it covers every agent — Agent-1,
    the ASO writer, the privacy mapper — instead of each validator re-doing it.
    Whitespace is collapsed for single-line fields only; `description` keeps its
    paragraphs, which is the whole point of a 4000-char field.
    """
    if isinstance(value, dict):
        return {k: _clean(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v, key) for v in value]
    if not isinstance(value, str):
        return value
    text = _JUNK.sub("", _ESCAPED_NL.sub("\n", value)).replace("\r\n", "\n").replace("\r", "\n")
    if key in _MULTILINE:
        # Collapse runs of blank lines, trim each line, keep paragraph breaks.
        lines = [ln.strip() for ln in text.split("\n")]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return " ".join(text.split())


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
