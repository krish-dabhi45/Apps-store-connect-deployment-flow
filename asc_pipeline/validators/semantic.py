"""Semantic validators — deterministic, no network, no LLM.

Ported from fastlane precheck rule *logic* (Ruby) and Apple limits. Each check
returns a list of Finding; empty list == pass. These feed the per-field repair
loop (error-fed regeneration) and the pre-push Output Validator.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from . import limits

_CURSE_HASHES_PATH = (
    Path(__file__).resolve().parent.parent / "resources" / "precheck" / "curse_words_en_us.txt"
)


@dataclass(frozen=True)
class Finding:
    field: str
    code: str
    message: str


@cache
def _curse_hash_set() -> frozenset[str]:
    # File is one SHA-256 hex digest per line (fastlane rules_data/curse_word_hashes/en_us.txt).
    return frozenset(
        line.strip() for line in _CURSE_HASHES_PATH.read_text().splitlines() if line.strip()
    )


def check_curse_words(field: str, text: str) -> list[Finding]:
    """Port of curse_words_rule.rb: lowercase, split on whitespace AND on
    non-word chars, union unique, SHA-256 hex each, match the committed set."""
    if not text.strip():
        return []
    lowered = text.lower()
    split_words = lowered.split()
    depunct = "".join(c if c.isalnum() else " " for c in lowered).split()
    words = list(dict.fromkeys(split_words + depunct))  # unique, order-preserving
    hits = [w for w in words if hashlib.sha256(w.encode("utf-8")).hexdigest() in _curse_hash_set()]
    if hits:
        return [Finding(field, "curse_words", f"found: {', '.join(hits)}")]
    return []


def check_copyright_date(field: str, text: str) -> list[Finding]:
    """Port of copyright_date_rule.rb: match \\b(?:19|20)\\d{2}\\b; fail if
    missing or in the future."""
    import re

    m = re.search(r"\b(?:19|20)\d{2}\b", text or "")
    if not m:
        return [Finding(field, "copyright_missing", "missing copyright year")]
    year = int(m.group(0))
    if year > _dt.datetime.now().year:
        return [Finding(field, "copyright_future", f"copyright year in future: {year}")]
    return []


def check_keywords_bytes(field: str, keywords: str) -> list[Finding]:
    """Keywords are limited by UTF-8 BYTES (100), not characters."""
    n = len(keywords.encode("utf-8"))
    if n > limits.KEYWORDS_MAX_BYTES:
        return [
            Finding(field, "keywords_too_long", f"{n} bytes > {limits.KEYWORDS_MAX_BYTES} byte limit")
        ]
    return []


def check_char_limit(field: str, text: str, max_chars: int) -> list[Finding]:
    n = len(text or "")
    if n > max_chars:
        return [Finding(field, "too_long", f"{n} chars > {max_chars} char limit")]
    return []


def check_keyword_name_redundancy(field: str, name: str, keywords: str) -> list[Finding]:
    """App Store search already indexes the app name, so repeating a name word
    in the comma-separated keywords field wastes the 100-byte budget. Case-
    insensitive, word-level (not substring) overlap between `name` and any
    single keyword token."""
    if not name or not keywords:
        return []
    name_words = {w.lower() for w in name.split() if w}
    hits = sorted({
        tok.strip() for tok in keywords.split(",")
        if tok.strip() and tok.strip().lower() in name_words
    })
    if hits:
        return [Finding(field, "keyword_name_redundant",
                        f"keyword(s) redundant with name: {', '.join(hits)}")]
    return []
