"""Concrete NVIDIA NIM client implementing the manufacture graph's LLMClient.

OpenAI-compatible chat completions at {base}/chat/completions. Each call is
field-scoped: a field-specific system prompt + the concept + the expected format,
returning a BARE STRING (the field value) — so there is no JSON to parse and no
structure to hallucinate. Repair feedback, when present, is appended as a
corrective instruction.

Rate limiting goes through the shared KeyPool (per-key token bucket, 429 reroute,
circuit breaker). The httpx transport is injectable so tests run offline.
"""

from __future__ import annotations

import logging
import time

import httpx

from .pool import CircuitOpen, KeyPool

log = logging.getLogger(__name__)


class NvidiaError(RuntimeError):
    pass


class NvidiaClient:
    def __init__(
        self,
        pool: KeyPool,
        base_url: str,
        model: str,
        temperature: float = 0.7,
        transport: httpx.BaseTransport | None = None,
        max_retries: int = 4,
        request_timeout: float = 180.0,
    ):
        self._pool = pool
        self._model = model
        self._temperature = temperature
        self._max_retries = max_retries
        # Accept either the API base (.../v1) or the full endpoint
        # (.../v1/chat/completions) as base_url, so a stray /chat/completions in
        # config doesn't produce a doubled path.
        base = base_url.rstrip("/")
        self._url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        # Long read timeout for reasoning models; short connect timeout so a dead
        # endpoint fails fast rather than hanging on connect.
        timeout = httpx.Timeout(connect=15.0, read=request_timeout,
                                write=request_timeout, pool=request_timeout)
        self._http = httpx.AsyncClient(transport=transport, timeout=timeout)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        repair_feedback: str | None = None,
        temperature: float | None = None,
    ) -> str:
        if repair_feedback:
            user_prompt = f"{user_prompt}\n\nYour previous output was rejected: {repair_feedback}. Fix it."
        body = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": self._temperature if temperature is None else temperature,
            "stream": False,
        }
        last_exc: Exception | None = None
        for attempt in range(1, self._max_retries + 1):
            log.info("nvidia request attempt %d/%d model=%s", attempt, self._max_retries, self._model)
            start = time.monotonic()
            try:
                async with self._pool.lease() as lease:
                    r = await self._http.post(
                        self._url,
                        headers={"Authorization": f"Bearer {lease.api_key}"},
                        json=body,
                    )
                    if r.status_code == 429:
                        retry_after = r.headers.get("Retry-After")
                        log.warning("nvidia 429 rate limited, attempt %d/%d (%.1fs)",
                                    attempt, self._max_retries, time.monotonic() - start)
                        lease.rate_limited(float(retry_after) if retry_after else None)
                        last_exc = NvidiaError("429 rate limited")
                        continue
                    if r.status_code >= 400:
                        lease.ok()  # not a rate-limit; don't cool the key
                        raise NvidiaError(f"NVIDIA {r.status_code}: {r.text[:200]}")
                    lease.ok()
                    log.info("nvidia request ok, attempt %d/%d (%.1fs)",
                             attempt, self._max_retries, time.monotonic() - start)
                    return self._extract(r.json())
            except CircuitOpen as e:
                raise NvidiaError(f"key pool exhausted: {e}") from e
            except httpx.TransportError as e:
                # ReadTimeout, ConnectError, etc. — not the key's fault, so don't
                # cool it; just retry. (The lease already released cleanly.)
                log.warning("nvidia transport error, attempt %d/%d (%.1fs): %s",
                            attempt, self._max_retries, time.monotonic() - start, e)
                last_exc = e
                continue
        raise NvidiaError(f"exhausted {self._max_retries} attempts: {last_exc}") from last_exc

    @staticmethod
    def _extract(payload: dict) -> str:
        try:
            return payload["choices"][0]["message"]["content"].strip()
        except (KeyError, IndexError, AttributeError) as e:
            raise NvidiaError(f"unexpected completion shape: {str(payload)[:200]}") from e
