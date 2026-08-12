"""Agent output -> dict.

Agents emit JSON (per their system prompts). `parse_json` strips any ``` fences
and parses; it falls back to the YAML loader (a JSON superset) so a stray
unquoted value still parses rather than hard-failing. LLMs tend to wrap output in
```json fences — those are stripped.
"""

from __future__ import annotations

import json

import yaml


class YamlParseError(ValueError):
    pass


def parse_json(text: str) -> dict | list:
    stripped = _strip_fences(text)
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        try:
            data = yaml.safe_load(stripped)  # JSON is valid YAML; tolerate minor slips
        except yaml.YAMLError as e:
            raise YamlParseError(str(e)) from e
    if data is None:
        raise YamlParseError("empty output")
    if not isinstance(data, (dict, list)):
        raise YamlParseError(f"expected an object or list, got {type(data).__name__}")
    return data


def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        lines = t.splitlines()
        lines = lines[1:]  # drop the opening ``` / ```yaml line
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        t = "\n".join(lines)
    return t
