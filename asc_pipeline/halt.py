"""Every halt/error type the pipeline can raise, in one place.

  InputBlocked    -> input validator rejects raw input.json (schema/legal gate).
  PipelineHalt     -> orchestrator-level halt, carries the stage name + reasons.
  HaltForHuman     -> phase runner halt that does NOT count against the retry cap
                      (a human gate: validation block, session-auth expiry, ...).
  RetriableError   -> phase runner halt that DOES count against the retry cap.
  ConsoleImportError -> App Store Connect console export could not be imported.
"""

from __future__ import annotations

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
