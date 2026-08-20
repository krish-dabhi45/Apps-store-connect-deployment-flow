"""Every halt/error type the pipeline can raise, in one place.

  InputBlocked    -> input validator rejects raw input.json (schema/legal gate).
  PipelineHalt     -> orchestrator-level halt, carries the stage name + reasons.
  HaltForHuman     -> phase runner halt that does NOT count against the retry cap
                      (a human gate: validation block, session-auth expiry, ...).
  RetriableError   -> phase runner halt that DOES count against the retry cap.
  ConsoleImportError -> App Store Connect console export could not be imported.
"""

from __future__ import annotations

import os
import signal
import sys

from .validators.semantic import Finding


class InputBlocked(Exception):
    def __init__(self, findings: list[Finding]):
        self.findings = findings
        super().__init__("; ".join(f"{f.field}: {f.message}" for f in findings))


class PipelineHalt(Exception):
    def __init__(self, stage: str, reasons: list[str]):
        self.stage = stage
        self.reasons = reasons
        super().__init__(f"halt at {stage}: " + "; ".join(reasons))


class RetriableError(RuntimeError):
    pass


class HaltForHuman(RuntimeError):
    pass


class ConsoleImportError(ValueError):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("; ".join(problems))


def install_sigint_hard_exit() -> None:
    """Make Ctrl+C stop the process at once.

    The pipeline runs the blocking browser login-wait via ``asyncio.to_thread``;
    those worker threads cannot be interrupted, and ``asyncio.run`` joins them at
    shutdown, so a normal ``KeyboardInterrupt`` hangs until the wait's full timeout
    elapses (minutes). Exit immediately instead (130 = 128 + SIGINT). A terminal
    Ctrl+C also signals the child process group, so a spawned Chrome gets the same
    SIGINT and exits. Must be called from the main thread.
    """
    def _die(_signum, _frame):
        print("\nInterrupted — stopping.", file=sys.stderr, flush=True)
        os._exit(130)
    signal.signal(signal.SIGINT, _die)
