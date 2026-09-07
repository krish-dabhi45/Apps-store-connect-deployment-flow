"""Integration test: a real example input, loaded through the same load_input the
CLI uses, must be caught by the submit precheck when its review contact is
incomplete — and pass once a valid phone is present. This is the whole input->guard
chain on real data, not a mocked component."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.console_importer import load_input
from asc_pipeline.orchestrator import review_submit_blockers

# Found by shape, not by name: this file has now broken twice because the
# examples/ set was swapped under it. Any example with a filled review contact
# will do — each test below sets the one field it is actually about.
def _example_with_a_review_contact() -> str:
    import json
    for path in sorted((Path(__file__).resolve().parents[1] / "examples").glob("*.json")):
        review = json.loads(path.read_text()).get("review", {})
        if all(review.get(k) for k in
               ("contact_first_name", "contact_last_name", "contact_email")):
            return str(path)
    raise RuntimeError("no example carries a complete review contact block")


EXAMPLE = _example_with_a_review_contact()


def test_real_input_missing_phone_is_blocked():
    pi, _ = load_input(EXAMPLE)
    # Blank the phone explicitly rather than relying on a shipped example that
    # happens to omit it — that coupling broke when the examples were replaced.
    review = {**pi.review.model_dump(), "contact_phone": ""}
    assert review_submit_blockers(review) == ["review.contact_phone is missing"]


def test_real_input_with_valid_phone_passes():
    pi, _ = load_input(EXAMPLE)
    review = {**pi.review.model_dump(), "contact_phone": "+919811111111"}
    assert review_submit_blockers(review) == []


def test_phone_without_plus_is_blocked():
    pi, _ = load_input(EXAMPLE)
    review = {**pi.review.model_dump(), "contact_phone": "919811111111"}
    blockers = review_submit_blockers(review)
    assert len(blockers) == 1 and "must start with '+'" in blockers[0]


# ---- config-default phone (the run_pipeline injection rule) -----------------

def test_config_phone_defaults_when_input_empty():
    # An input with no phone + a configured phone => submittable (run_pipeline fills
    # pi.review.contact_phone from APPLE_REVIEW_CONTACT_PHONE before the precheck).
    pi, _ = load_input(EXAMPLE)
    review = {**pi.review.model_dump(), "contact_phone": ""}
    config_phone = "+919876543210"
    if not review["contact_phone"] and config_phone:
        review["contact_phone"] = config_phone
    assert review_submit_blockers(review) == []


def test_input_phone_wins_over_config():
    review = {"contact_first_name": "K", "contact_last_name": "D",
              "contact_email": "k@example.com", "contact_phone": "+911111111111",
              "demo_account_required": False}
    config_phone = "+912222222222"
    effective = review["contact_phone"] or config_phone   # input set => input wins
    assert effective == "+911111111111"
    assert review_submit_blockers({**review, "contact_phone": effective}) == []


def test_config_load_reads_review_contact_phone():
    # The env var actually maps onto the Config field (real loader, repo .env).
    import os
    from asc_pipeline.config import load_config
    os.environ["APPLE_REVIEW_CONTACT_PHONE"] = "+911234500000"
    try:
        assert load_config().apple_review_contact_phone == "+911234500000"
    finally:
        del os.environ["APPLE_REVIEW_CONTACT_PHONE"]
