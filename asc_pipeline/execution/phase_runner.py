"""Deploy phase runner — sequential phases with halt boundaries and resume.

Phases run in PHASE_ORDER. Each phase has an async handler(job) that must be
IDEMPOTENT (read live -> compare -> skip/set -> read-back) so a resume never
double-applies. A handler raising:
  - RetriableError  -> status HALTED, attempt++; if attempts exhausted, FAILED.
                       The workflow stops and can be resumed later at this phase.
  - HaltForHuman    -> status HALTED but attempt is NOT counted against the cap
                       (a human gate, e.g. session-auth expiry). Resume re-enters.
  - any other Exception -> treated as RetriableError.

Skipping a phase is the HANDLER's responsibility, not the runner's: a handler
that decides its work is unnecessary (e.g. push_session when App Privacy Data
Types are unchanged) simply returns. The runner stays generic and knows nothing
about specific phases' semantics.
"""

from __future__ import annotations

from typing import Awaitable, Callable

from ..halt import HaltForHuman, RetriableError
from .jobs import PHASE_ORDER, Job, JobStore, Phase, Status

Handler = Callable[[Job], Awaitable[None]]


async def run(
    job_id: str,
    store: JobStore,
    handlers: dict[Phase, Handler],
    max_attempts_per_phase: int = 3,
) -> Job:
    job = store.get(job_id)
    if job is None:
        raise KeyError(f"job {job_id!r} not found")
    if job.status in (Status.DONE, Status.FAILED):
        return job

    start = PHASE_ORDER.index(job.phase) if job.phase in PHASE_ORDER else len(PHASE_ORDER)
    for phase in PHASE_ORDER[start:]:
        job.phase, job.status, job.last_error = phase, Status.RUNNING, None
        store.save(job)
        try:
            await handlers[phase](job)
        except HaltForHuman as e:
            job.status, job.last_error = Status.HALTED, f"human:{e}"
            store.save(job)
            return job
        except Exception as e:
            # A deterministic error (a 4xx that carries retriable=False, e.g. a
            # conflict a handler did not converge) will get the identical answer on
            # every re-attempt, so retrying it only burns the budget to FAILED and
            # hides Apple's message. Halt cleanly on the FIRST hit — no attempt
            # count — so a resume re-enters once the operator fixes the cause.
            # RetriableError, network blips, and any exception WITHOUT the flag keep
            # the conservative retry-then-FAIL behaviour (default retriable=True).
            if not getattr(e, "retriable", True):
                job.status, job.last_error = Status.HALTED, f"{type(e).__name__}:{e}"
                store.save(job)
                return job
            job.attempt_count += 1
            job.last_error = f"{type(e).__name__}:{e}"
            job.status = Status.FAILED if job.attempt_count >= max_attempts_per_phase else Status.HALTED
            store.save(job)
            return job

        job.attempt_count = 0  # phase cleared — reset the per-phase counter

    job.phase, job.status = Phase.DONE, Status.DONE
    store.save(job)
    return job
