"""Shared LLM API-key pool.

Each key gets its own bucket of PERPLEXITY_RPM requests per minute (default 40), so N
keys multiply the ceiling. This is a batch-throughput tool: for a single app
(~8 field calls) the ceiling is never touched — latency dominates. It matters
when many submissions run concurrently.

Mechanics (all injectable for offline testing via `clock`/`sleep`):
  - Per-key token bucket: capacity = rpm, refill = rpm/60 tokens/sec, starts full.
  - Selection: among keys usable *now*, pick the one with the most tokens.
  - 429 handling: on rate_limited(), drain that key's bucket and cool it down
    (honor server Retry-After if given, else `cooldown_default`); routing falls
    to the sibling key.
  - Global in-flight cap: an asyncio.Semaphore so a retry storm can't overrun
    both keys at once.
  - Circuit breaker: if every key has failed >= breaker_threshold consecutive
    times, or the soonest key won't be free within max_wait, raise CircuitOpen
    so the caller halts the phase instead of hammering.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass


class CircuitOpen(RuntimeError):
    """All keys exhausted / cooling beyond max_wait — stop calling."""


@dataclass
class _Key:
    api_key: str
    capacity: float
    refill_per_s: float
    tokens: float
    updated: float
    cooldown_until: float = 0.0
    fails: int = 0

    def _refill(self, now: float) -> None:
        if now > self.updated:
            self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.refill_per_s)
            self.updated = now

    def available_at(self, now: float) -> float:
        """Earliest wall-clock time this key can serve one request."""
        self._refill(now)
        if self.tokens >= 1.0:
            return max(now, self.cooldown_until)
        needed = 1.0 - self.tokens
        token_ready = self.updated + needed / self.refill_per_s
        return max(token_ready, self.cooldown_until)


class KeyLease:
    """Handed to the caller for one request; report the outcome explicitly."""

    def __init__(self, pool: "KeyPool", key: _Key):
        self.api_key = key.api_key
        self._pool = pool
        self._key = key
        self._reported = False

    def ok(self) -> None:
        self._reported = True
        self._key.fails = 0

    def rate_limited(self, retry_after: float | None = None) -> None:
        self._reported = True
        k = self._key
        now = self._pool._clock()
        k.fails += 1
        k.tokens = 0.0
        k.cooldown_until = now + (retry_after if retry_after is not None else self._pool._cooldown_default)


class KeyPool:
    def __init__(
        self,
        api_keys: list[str],
        rpm: int = 40,
        max_inflight: int | None = None,
        cooldown_default: float = 5.0,
        max_wait: float = 120.0,
        breaker_threshold: int = 5,
        clock=time.monotonic,
        sleep=asyncio.sleep,
    ):
        if not api_keys:
            raise ValueError("api_keys must be non-empty")
        self._clock = clock
        self._sleep = sleep
        self._cooldown_default = cooldown_default
        self._max_wait = max_wait
        self._breaker_threshold = breaker_threshold
        now = clock()
        self._keys = [_Key(k, float(rpm), rpm / 60.0, float(rpm), now) for k in api_keys]
        self._sem = asyncio.Semaphore(max_inflight or len(api_keys))

    async def _select(self) -> _Key:
        while True:
            now = self._clock()
            if all(k.fails >= self._breaker_threshold for k in self._keys):
                raise CircuitOpen("all keys past failure threshold")
            usable = [k for k in self._keys if k.available_at(now) <= now]
            if usable:
                k = max(usable, key=lambda k: k.tokens)
                k.tokens -= 1.0
                return k
            soonest = min(k.available_at(now) for k in self._keys)
            delay = soonest - now
            if delay > self._max_wait:
                raise CircuitOpen(f"soonest key free in {delay:.1f}s > max_wait {self._max_wait}s")
            await self._sleep(delay)

    @asynccontextmanager
    async def lease(self):
        async with self._sem:
            key = await self._select()
            lease = KeyLease(self, key)
            try:
                yield lease
            finally:
                if not lease._reported:
                    key.fails = 0  # no explicit report -> treat as success
