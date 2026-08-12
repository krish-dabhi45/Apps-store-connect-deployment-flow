"""Offline tests for the NVIDIA key pool using a fake clock (no real time, no API)."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.generation.llm.pool import CircuitOpen, KeyPool


class FakeClock:
    """Virtual time: sleep() advances the clock instead of blocking."""

    def __init__(self):
        self.t = 1000.0

    def now(self):
        return self.t

    async def sleep(self, d):
        self.t += d


def new_pool(clock, **kw):
    return KeyPool(["KEY_A", "KEY_B"], rpm=40, clock=clock.now, sleep=clock.sleep, **kw)


def test_combined_ceiling_no_wait():
    clock = FakeClock()
    pool = new_pool(clock)

    async def run():
        used = []
        for _ in range(80):  # two full buckets = 80 requests, zero simulated wait
            async with pool.lease() as lease:
                used.append(lease.api_key)
                lease.ok()
        assert clock.now() == 1000.0  # never slept
        # 81st must wait for a refill (60s / 40 = 1.5s per token)
        async with pool.lease() as lease:
            lease.ok()
        assert clock.now() > 1000.0

    asyncio.run(run())


def test_429_reroutes_to_sibling():
    clock = FakeClock()
    pool = new_pool(clock)

    async def run():
        async with pool.lease() as lease:
            first = lease.api_key
            lease.rate_limited(retry_after=30)  # cool this key 30s
        # next lease within 30s must be the other key
        async with pool.lease() as lease:
            assert lease.api_key != first
            lease.ok()

    asyncio.run(run())


def test_circuit_opens_when_all_keys_fail():
    clock = FakeClock()
    pool = new_pool(clock, breaker_threshold=2, max_wait=120)

    async def run():
        # fail both keys twice each -> breaker
        for _ in range(2):
            for _ in range(2):
                async with pool.lease() as lease:
                    lease.rate_limited(retry_after=1)
                clock.t += 2  # let cooldown lapse so we can fail again
        try:
            async with pool.lease() as lease:
                lease.ok()
            assert False, "expected CircuitOpen"
        except CircuitOpen:
            pass

    asyncio.run(run())


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")
