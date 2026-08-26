"""Regression: the deploy PUSH_SESSION phase must read the session from the SAME
path the dashboard paste / resolve_iris_for_run / Chrome recover WRITE to.

The bug: _run built SessionAuth(cfg.apple_id, cfg.apple_session_state_path). That
raw field is None unless APPLE_SESSION_STATE_PATH is set, so PUSH_SESSION looked at
a null path — cookie_header() raised and recover(None) returned False without
reading Chrome — halting even when a session had been captured or pasted to the
default path. The fix routes the deploy session through session_state_path(cfg),
the same resolver every writer uses.
"""

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.orchestrator import session_state_path, DEFAULT_SESSION_STATE_PATH
from asc_pipeline.execution.auth.session import (
    SessionAuth, SessionAuthUnavailable, write_session_from_cookie_header)


def test_unset_path_resolves_to_a_real_default_not_none():
    cfg = SimpleNamespace(apple_session_state_path=None)
    assert session_state_path(cfg) == DEFAULT_SESSION_STATE_PATH
    assert session_state_path(cfg)                     # truthy — never None
    cfg2 = SimpleNamespace(apple_session_state_path="/custom/s.json")
    assert session_state_path(cfg2) == "/custom/s.json"


def test_pasted_session_is_read_back_by_the_deploy_session():
    with tempfile.TemporaryDirectory() as d:
        cfg = SimpleNamespace(apple_id=None,
                              apple_session_state_path=str(Path(d) / "s.json"))
        # write side (what /api/session does)
        write_session_from_cookie_header("myacinfo=ABC; itctx=XYZ",
                                         session_state_path(cfg))
        # read side (what PUSH_SESSION does), via the SAME resolver
        header = SessionAuth(cfg.apple_id, session_state_path(cfg)).cookie_header()
        assert "myacinfo=ABC" in header and "itctx=XYZ" in header


def test_null_path_is_the_old_failure():
    try:
        SessionAuth(None, None).cookie_header()
    except SessionAuthUnavailable:
        return
    raise AssertionError("None path should raise SessionAuthUnavailable")


if __name__ == "__main__":
    test_unset_path_resolves_to_a_real_default_not_none()
    test_pasted_session_is_read_back_by_the_deploy_session()
    test_null_path_is_the_old_failure()
    print("OK: deploy session reads the same path the paste/recover write")
