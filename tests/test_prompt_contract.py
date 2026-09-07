"""The prompts are code: the validators enforce numbers the prompts state, and
an edit that drifts from them is invisible until a live run halts.

One provider, two prompts: AGENT2_CONTENT writes the whole listing and
AGENT3_PRIVACY classifies the data declaration.
"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.generation.prompts import AGENT2_CONTENT, AGENT3_PRIVACY
from asc_pipeline.validators import limits, semantic


def _range(prompt: str, label: str) -> tuple[int, int]:
    """The "24-30" the prompt states for a field."""
    m = re.search(rf"{label}[^\n]*?(\d+)-(\d+)", prompt)
    assert m, f"{label}: the prompt states no range"
    return int(m.group(1)), int(m.group(2))


def test_agent1s_prompt_asks_for_every_field_the_aggregator_ships():
    """One agent writes the whole listing. A field missing from its schema is a
    field the aggregator has nothing to put in the submission."""
    from asc_pipeline.generation.content_generator import _REQUIRED_CONTENT

    for field in _REQUIRED_CONTENT:
        assert f'"{field}"' in AGENT2_CONTENT, f"{field} is missing from the output schema"

    for label, floor, cap in (("promotionalText", limits.PROMOTIONAL_TEXT_MIN_CHARS,
                               limits.PROMOTIONAL_TEXT_MAX_CHARS),
                              ("description", limits.DESCRIPTION_MIN_CHARS,
                               limits.DESCRIPTION_MAX_CHARS),
                              ("name", limits.NAME_MIN_CHARS, limits.NAME_MAX_CHARS),
                              ("subtitle", limits.SUBTITLE_MIN_CHARS, limits.SUBTITLE_MAX_CHARS),
                              ("keywords", limits.KEYWORDS_MIN_BYTES, limits.KEYWORDS_MAX_BYTES)):
        low, high = _range(AGENT2_CONTENT, label)
        assert floor <= low <= high <= cap, \
            f"{label}: the prompt asks for {low}-{high}, the validator accepts {floor}-{cap}"


def test_every_word_agent2s_prompt_bans_is_a_word_the_validator_bans():
    """A prompt that forbids a word the validator allows costs the model
    vocabulary for nothing — and the reverse, a validator banning what the prompt
    never mentioned, is the "elevation" halt: rejected with no way to know why."""
    banned_line = re.search(r"Banned words:([^\n.]*)", AGENT2_CONTENT)
    assert banned_line, "Agent-2's prompt no longer lists the banned words"
    for word in (w.strip(" .") for w in banned_line.group(1).split(",")):
        assert semantic.check_banned_words("f", f"a {word} thing"), \
            f"the prompt bans {word!r} but the validator accepts it"


def test_agent3s_prompt_carries_apples_enums_verbatim():
    """Agent-3 is a classifier: every value it may emit has to be in the prompt,
    because the validator accepts nothing else."""
    assert "PURPOSE ENUM" in AGENT3_PRIVACY and "DATA TYPE ENUM" in AGENT3_PRIVACY
    from asc_pipeline.validators.privacy_catalog import DATA_TYPE_NAMES, PURPOSE_NAMES
    for purpose in PURPOSE_NAMES:
        assert purpose in AGENT3_PRIVACY, f"purpose {purpose!r} is missing from the prompt"
    for data_type in DATA_TYPE_NAMES:
        assert data_type in AGENT3_PRIVACY, f"data type {data_type!r} is missing from the prompt"
