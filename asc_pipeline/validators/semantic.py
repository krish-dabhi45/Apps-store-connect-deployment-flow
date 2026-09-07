"""Semantic validators — deterministic, no network, no LLM.

Ported from fastlane precheck rule *logic* (Ruby) and Apple limits. Each check
returns a list of Finding; empty list == pass. These feed the per-field repair
loop (error-fed regeneration) and the pre-push Output Validator.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import re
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


# ---------------------------------------------------------------------------
# Text hygiene — model artifacts scrubbed BEFORE any check reads the string.
#
# Everything below runs on the way out of generation/yaml_io.parse_json, so no
# validator ever sees model noise and nothing noisy can reach Apple. It lives
# here rather than in yaml_io because the pre-push Output Validator needs the
# same rules as a backstop: `scrub` removes, `check_llm_noise` proves it was
# removed. One definition, both call sites.
# ---------------------------------------------------------------------------

# Junk that survives INSIDE a parsed string value. A chat template's control
# tokens routinely land there, and on a reasoning model so do think delimiters.
# Each is a character Apple would publish verbatim and each spends the 30-char
# name/subtitle budget — a stray "<|im_end|>" is 10 of the 30.
_JUNK = re.compile(
    r"<\|[^|>]{0,64}\|>"                                  # <|im_end|>, <|eot_id|>, <|endoftext|>
    r"|</?(?:think|thinking|reasoning|answer|response)>"   # reasoning delimiters
    r"|[\u200b-\u200f\u202a-\u202e\u2028\u2029\ufeff]"     # zero-width, bidi marks, BOM, LS/PS
    r"|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"                   # C0 controls, keeping \t \n \r
)

# Models double-escape under structured output, so a line break arrives as the
# two characters \ and n inside an already-parsed string. Apple prints that
# literally. Turn it back into the break the model meant.
# ponytail: this also rewrites a literal backslash-n inside prose, so a Windows
# path would be mangled. No App Store metadata field carries one; make it
# per-field opt-in if that ever changes.
_ESCAPED_NL = re.compile(r"\\r\\n|\\n|\\r")

# Typographic characters an LLM emits that a human writing App Store copy does
# not. The em-dash is the headline case: it is the single strongest tell of
# generated prose, it is the one Apple reviewers and users both read as
# machine-written, and it costs 3 UTF-8 bytes in the byte-metered keywords
# field against 1 for the hyphen it replaces. Smart quotes, ellipsis and
# non-breaking spaces ride along for the same two reasons.
# Folded to ASCII rather than deleted: dropping "text — more" to "textmore"
# would destroy the sentence; "text - more" preserves it.
_TYPOGRAPHIC = {
    0x2010: "-", 0x2011: "-", 0x2012: "-", 0x2013: "-",   # hyphens, figure/en dash
    0x2014: "-", 0x2015: "-", 0x2212: "-",                 # EM DASH, horizontal bar, minus
    0x2018: "'", 0x2019: "'", 0x201a: "'", 0x201b: "'",    # single smart quotes
    0x201c: '"', 0x201d: '"', 0x201e: '"', 0x201f: '"',    # double smart quotes
    0x2032: "'", 0x2033: '"', 0x00b4: "'", 0x02bc: "'",    # primes, acute accent
    0x2026: "...",                                          # ellipsis
    0x00a0: " ", 0x2007: " ", 0x2009: " ", 0x202f: " ",     # non-breaking / thin spaces
    0x2022: "-", 0x2023: "-", 0x25aa: "-", 0x25cf: "-",     # bullet glyphs -> the "- " the prompt asks for
}

# Apple's only genuinely multi-line metadata. Everything else — name, subtitle,
# keywords, promotionalText, titleSuffix, every enum and date — is one line, so
# a newline in it is model noise, never intent. Listing the exceptions rather
# than the rule means a new single-line field is clean by default.
MULTILINE_FIELDS = frozenset({"description", "whatsNew", "reviewNotes"})


def scrub(text: str, *, multiline: bool = False) -> str:
    """Remove model artifacts from one string: control tokens, think delimiters,
    zero-width/bidi characters, literal `\\n` escapes, em-dashes and the rest of
    the LLM typography, and stray whitespace.

    Single-line fields collapse all whitespace; `multiline` keeps paragraph
    breaks, which is the whole point of a 4000-char description.
    """
    if not isinstance(text, str):
        return text
    text = _ESCAPED_NL.sub("\n", text).replace("\r\n", "\n").replace("\r", "\n")
    text = _JUNK.sub("", text).translate(_TYPOGRAPHIC)
    if multiline:
        lines = [ln.strip() for ln in text.split("\n")]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return " ".join(text.split())


def check_llm_noise(field: str, text: str) -> list[Finding]:
    """Backstop: fires only if a string reached the gate without being scrubbed.
    `scrub` is idempotent, so on the normal path this is always empty — a hit
    means a value was built after parse time and skipped the cleaning."""
    if not isinstance(text, str) or not text:
        return []
    cleaned = scrub(text, multiline=field.rsplit(".", 1)[-1] in MULTILINE_FIELDS)
    if cleaned != text:
        return [Finding(field, "llm_noise",
                        "contains model artifacts (em-dash, smart quotes, control tokens, "
                        "or stray whitespace) that must be scrubbed before push")]
    return []


# ---------------------------------------------------------------------------
# Word machinery — shared by Agent-1, Agent-2 and the Output Validator.
# ---------------------------------------------------------------------------

# Words that carry no search intent. A shared field can hold "the" or "your"
# twice without wasting a ranking slot, so overlap checks ignore these.
STOPWORDS = frozenset(
    ("the a an and or for to of in on at by is it as be we our us you your my this that with "
     "app apps free best top get more time can will just all any not new now use from have amp "
     "has are one out who why how but their they them then than into over about most also make "
     "per set day days built around show data stays tracks pro adds when what where each every "
     "its it's do does no yes if so up off down out very much many few both same other than").split())


def words(text: str) -> set[str]:
    """Every word as written — no stopword list, no length floor. Used for
    exclusion sets, where dropping "ad", "tv", "ai" or "vpn" is the bug."""
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


_SUFFIXES = ("ing", "ers", "er", "ed", "es", "ly", "ion", "ment", "s")


def root(word: str) -> str:
    """Morphological root for keyword DE-DUPLICATION. Apple's search engine stems
    the keyword field, so "browse", "browser" and "browsing" all match one query —
    shipping all three spends three of the 100 bytes on a single keyword. This
    strips the common English inflections plus a trailing "e" so those variants
    collapse to one root, while keeping genuinely different words apart
    ("private"->"privat", "privacy"->"privacy").

    It only has to be CONSISTENT across a word's own variants, not linguistically
    correct: "code"->"cod" is fine because "coder"/"coding" also land on "cod".
    """
    w = word.lower()
    for suf in _SUFFIXES:
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            w = w[: -len(suf)]
            break
    return w[:-1] if len(w) > 3 and w.endswith("e") else w


def stem(word: str) -> str:
    """Crude singular form, for VERIFICATION matching (is this term in the
    verified table?) where `root`'s looser conflation would wrongly ACCEPT a
    word. Trailing -s only: real stemming would start conflating unrelated
    terms."""
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def content_roots(text: str) -> set[str]:
    """Roots of the words in `text` that actually carry search intent."""
    return {root(w) for w in words(text) if w not in STOPWORDS and len(w) > 2}


# Priority order, heaviest ranking field first. Apple indexes name, subtitle and
# keywords as ONE bag of words and builds query combinations across them, so a
# word repeated between two of them buys nothing and costs a slot in the smaller
# budget. promotionalText is not search-indexed, but it renders directly above
# the description, so repeating the subtitle there is duplicated visible copy.
# When two fields collide the LATER one is told to change, because the earlier
# one is the heavier ranking surface.
OVERLAP_FIELDS = ("name", "subtitle", "keywords", "promotionalText")


def check_field_overlap(values: dict, prefix: str = "") -> list[Finding]:
    """No content word may appear in two of name / subtitle / keywords /
    promotionalText.

    Root-level via `root`, so "tracker" collides with "tracks". Stopwords and
    words of two characters or fewer are ignored — "the" appearing twice is not
    a wasted ranking slot. Fields absent from `values` are skipped.
    """
    findings: list[Finding] = []
    seen: dict[str, str] = {}                    # root -> the field that claimed it
    for field in OVERLAP_FIELDS:
        text = values.get(field)
        if not isinstance(text, str) or not text.strip():
            continue
        dupes: dict[str, str] = {}               # word as written -> owning field
        for w in sorted(words(text)):
            if w in STOPWORDS or len(w) <= 2:
                continue
            r = root(w)
            if r in seen and seen[r] != field:
                dupes[w] = seen[r]
            else:
                seen.setdefault(r, field)
        if dupes:
            detail = ", ".join(f"{w!r} (already in {owner})" for w, owner in sorted(dupes.items()))
            findings.append(Finding(
                f"{prefix}{field}", "field_overlap",
                f"repeats word(s) from another field: {detail}. Apple indexes name, "
                f"subtitle and keywords as one bag of words, so a repeat wastes a "
                f"ranking slot — rewrite {field} with different terms"))
    return findings


def check_budget_use(field: str, text: str, minimum: int, cap: int,
                     *, unit: str = "chars") -> list[Finding]:
    """An unspent character is a query the app cannot be found by, so a field
    that stops far short of Apple's cap is a defect, not a nicety. `unit`
    is "bytes" for keywords (UTF-8 metered) and "chars" everywhere else."""
    n = len((text or "").encode("utf-8")) if unit == "bytes" else len(text or "")
    if n < minimum:
        return [Finding(field, "budget_underused",
                        f"only {n} of {cap} {unit} used (write at least {minimum}) — "
                        f"unused budget is search surface the app forfeits")]
    return []


# ---------------------------------------------------------------------------
# Banned filler — the vague marketing vocabulary Agent-2's prompt forbids.
#
# Prompt-only enforcement is probabilistic, exactly like the character caps: the
# model is told not to write "seamless" and writes it anyway. This makes the ban
# decidable. Not auto-stripped, because deleting an adjective mid-sentence
# ("a seamless export" -> "a export") breaks the copy — only the model can
# rewrite the sentence, so this returns a Finding and the repair loop asks it to.
# ---------------------------------------------------------------------------

BANNED_FILLER = (
    "seamless seamlessly effortless effortlessly elevate unleash unlock empower "
    "revolutionary revolutionize robust powerful intuitive").split()
# Matched at ROOT level (semantic.root), so the inflections come free:
# "unlocked"/"unlocks" -> "unlock", "intuitively" -> "intuitive". "power" and
# "powered" root to "power", not "powerful", so a real feature word survives.
_BANNED_ROOTS = frozenset(root(w) for w in BANNED_FILLER)
# Root matching is blunt in exactly one place: "elevation" roots to "elevat",
# the same as the marketing verb "elevate". For a running, hiking or cycling app
# elevation is a measurement — "1,240 m of elevation gain" — and rejecting it
# cost a live run three repair rounds and about twelve minutes before it halted,
# because the model has no other word for the thing. The verb forms stay banned:
# "elevate", "elevated", "elevating" are the marketing use.
_CONCRETE_DESPITE_ROOT = frozenset(("elevation", "elevations"))
# The hyphenated ones cannot go through `words`, which splits on the hyphen and
# would leave "game" and "edge" as the only tokens to match — both legitimate.
_BANNED_PHRASES = re.compile(r"game[\s-]?chang\w*|cutting[\s-]?edge|state[\s-]?of[\s-]?the[\s-]?art",
                             re.IGNORECASE)


def check_banned_words(field: str, text: str) -> list[Finding]:
    """Vague marketing filler ("seamless", "game-changer") reads as machine-written
    to a reviewer and says nothing about the app. Rejects, never edits."""
    if not text:
        return []
    hits = sorted({w for w in words(text)
                   if root(w) in _BANNED_ROOTS and w not in _CONCRETE_DESPITE_ROOT})
    hits += sorted({m.group(0).lower() for m in _BANNED_PHRASES.finditer(text)})
    if hits:
        return [Finding(field, "banned_filler",
                        f"banned vague/filler wording: {', '.join(hits)} — rewrite the "
                        f"sentence with a concrete detail from the input instead")]
    return []
