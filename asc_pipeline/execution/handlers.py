"""Wires the phase runner (phase_runner.py) to the real Execution Layer work:
output_validate.py, push_api.py, push_session.py.
"""

from __future__ import annotations

from functools import partial

from .asc_client import AscClient
from .auth.session import SessionAuth
from .jobs import Phase
from .output_validate import validate_handler
from .phase_runner import Handler
from .push_api import push_api_handler
from .push_session import push_session_handler


def build_handlers(client: AscClient, session: SessionAuth) -> dict[Phase, Handler]:
    return {
        Phase.VALIDATE: validate_handler,
        Phase.PUSH_API: partial(push_api_handler, client=client),
        Phase.PUSH_SESSION: partial(push_session_handler, session=session),
    }
