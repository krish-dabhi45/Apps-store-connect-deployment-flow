"""Operator defaults: the dashboard remembers the review contact + privacy-policy
URL from the last deploy and pre-fills them into the next form. Entering new
values overwrites the remembered set; leaving a field blank keeps the prior one.
"""
from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

from asc_pipeline.dashboard import server


def _isolate_defaults():
    tmp = Path(tempfile.mktemp(suffix=".json"))
    server.DEFAULTS_PATH = tmp
    return tmp


def test_first_deploy_remembers_all_fields():
    tmp = _isolate_defaults()
    try:
        server._remember_defaults({
            "review": {"contact_first_name": "Mittal", "contact_last_name": "Vagadiya",
                       "contact_email": "a@b.com", "contact_phone": "+919638919532"},
            "urls": {"privacy_policy_url": "https://policy.example/p"}})
        d = server._load_defaults()
        assert d == {
            "review.contact_first_name": "Mittal",
            "review.contact_last_name": "Vagadiya",
            "review.contact_email": "a@b.com",
            "review.contact_phone": "+919638919532",
            "urls.privacy_policy_url": "https://policy.example/p"}
    finally:
        tmp.unlink(missing_ok=True)


def test_blank_keeps_prior_new_value_overwrites():
    tmp = _isolate_defaults()
    try:
        server._remember_defaults({
            "review": {"contact_first_name": "Mittal", "contact_email": "a@b.com"},
            "urls": {"privacy_policy_url": "https://policy.example/p"}})
        # next deploy: blank first name, changed email, no urls section at all
        server._remember_defaults({
            "review": {"contact_first_name": "", "contact_email": "new@b.com"}})
        d = server._load_defaults()
        assert d["review.contact_first_name"] == "Mittal"        # blank didn't wipe
        assert d["review.contact_email"] == "new@b.com"          # new value won
        assert d["urls.privacy_policy_url"] == "https://policy.example/p"  # omitted kept
    finally:
        tmp.unlink(missing_ok=True)


def test_load_sanitizes_unknown_and_nonstring_keys():
    tmp = _isolate_defaults()
    try:
        tmp.write_text(json.dumps({
            "review.contact_email": "x@y.com", "evil": "drop me", "n": 5}))
        assert server._load_defaults() == {"review.contact_email": "x@y.com"}
    finally:
        tmp.unlink(missing_ok=True)


def test_missing_file_is_empty_not_an_error():
    server.DEFAULTS_PATH = Path(tempfile.mktemp(suffix=".json"))  # never created
    assert server._load_defaults() == {}


def test_api_defaults_returns_saved_values():
    tmp = _isolate_defaults()
    try:
        server._remember_defaults({"urls": {"privacy_policy_url": "https://p/x"}})
        r = asyncio.run(server.api_defaults())
        assert r["ok"] and r["defaults"]["urls.privacy_policy_url"] == "https://p/x"
    finally:
        tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    for k, v in dict(globals()).items():
        if k.startswith("test_"):
            v()
    print("OK")
