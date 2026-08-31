"""Durable job store for the deploy workflow — the 'no Temporal' choice.

One row per submission carries all durable state, so resume is a SELECT and a
re-entry at the stored phase. Implemented over sqlite3 (stdlib) so it runs and
tests offline; the schema maps 1:1 to Postgres for production:

    CREATE TABLE jobs (
        id            TEXT PRIMARY KEY,
        phase         TEXT NOT NULL,          -- Phase enum
        status        TEXT NOT NULL,          -- Status enum
        attempt_count INTEGER NOT NULL DEFAULT 0,
        last_error    TEXT,
        payload       JSONB NOT NULL,         -- the Submission + deploy context
        updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
    );

Phases run in order; a halt persists the failed phase and stops. Idempotency
(safe re-run of a phase) is the phase handler's responsibility via read-back
reconcile — the store only tracks where we are.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from enum import Enum


class Phase(str, Enum):
    VALIDATE = "VALIDATE"
    PUSH_API = "PUSH_API"
    PUSH_SESSION = "PUSH_SESSION"
    DONE = "DONE"


class Status(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    HALTED = "HALTED"   # retriable — resume re-enters this phase
    FAILED = "FAILED"   # attempts exhausted — needs human
    DONE = "DONE"


PHASE_ORDER = (Phase.VALIDATE, Phase.PUSH_API, Phase.PUSH_SESSION)


@dataclass
class Job:
    id: str
    phase: Phase
    status: Status
    attempt_count: int
    last_error: str | None
    payload: dict
    updated_at: float


class JobStore:
    def __init__(self, path: str = ":memory:"):
        self._c = sqlite3.connect(path)
        self._c.execute(
            """CREATE TABLE IF NOT EXISTS jobs (
                 id TEXT PRIMARY KEY, phase TEXT NOT NULL, status TEXT NOT NULL,
                 attempt_count INTEGER NOT NULL DEFAULT 0, last_error TEXT,
                 payload TEXT NOT NULL, updated_at REAL NOT NULL)"""
        )
        self._c.commit()

    def create(self, job_id: str, payload: dict) -> Job:
        job = Job(job_id, Phase.VALIDATE, Status.PENDING, 0, None, payload, time.time())
        self._c.execute(
            "INSERT INTO jobs VALUES (?,?,?,?,?,?,?)",
            (job.id, job.phase, job.status, job.attempt_count, job.last_error,
             json.dumps(job.payload), job.updated_at),
        )
        self._c.commit()
        return job

    def get(self, job_id: str) -> Job | None:
        row = self._c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            return None
        return Job(row[0], Phase(row[1]), Status(row[2]), row[3], row[4],
                   json.loads(row[5]), row[6])

    def list(self) -> list[Job]:
        """All jobs, most-recently-updated first."""
        rows = self._c.execute("SELECT * FROM jobs ORDER BY updated_at DESC").fetchall()
        return [Job(r[0], Phase(r[1]), Status(r[2]), r[3], r[4], json.loads(r[5]), r[6])
                for r in rows]

    def save(self, job: Job) -> None:
        job.updated_at = time.time()
        self._c.execute(
            "UPDATE jobs SET phase=?, status=?, attempt_count=?, last_error=?, payload=?, updated_at=? WHERE id=?",
            (job.phase, job.status, job.attempt_count, job.last_error,
             json.dumps(job.payload), job.updated_at, job.id),
        )
        self._c.commit()

    def delete(self, job_id: str) -> None:
        """Drop a job row. Used to discard a terminally-FAILED job before a clean
        re-run, so the store does not accumulate poisoned rows."""
        self._c.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        self._c.commit()
