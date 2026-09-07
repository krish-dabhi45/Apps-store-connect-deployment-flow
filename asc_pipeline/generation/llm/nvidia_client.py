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

import asyncio
import json
import logging
import time
import httpx

from .pool import CircuitOpen, KeyPool

log = logging.getLogger(__name__)

SERVER_ERROR_STATUSES = frozenset({500, 502, 503, 504})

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
        max_tokens: int | None = None,
        retry_backoff_seconds: float = 2.0,
        retry_backoff_cap_seconds: float = 30.0,
        sleep=asyncio.sleep,
    ):
        self._pool = pool
        self._model = model
        self._temperature = temperature
        self._max_retries = max_retries
        self._max_tokens = max_tokens
        self._retry_backoff = retry_backoff_seconds
        self._retry_backoff_cap = retry_backoff_cap_seconds
        self._sleep = sleep  # injectable so retry tests run without real waiting
        base = base_url.rstrip("/")
        self._url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        # The completion is streamed (stream=True), so `read` is the max wait for
        # the NEXT chunk — the first chunk included. A reasoning model thinks for
        # minutes before emitting a token, so any finite read timeout shorter than
        # that aborts every attempt with ReadTimeout before a byte arrives. A value
        # <= 0 disables the read/write/pool timeouts entirely — wait as long as the
        # model needs. `connect` stays finite so an unreachable endpoint still fails
        # fast instead of hanging forever.
        rw = None if request_timeout <= 0 else request_timeout
        timeout = httpx.Timeout(connect=15.0, read=rw, write=rw, pool=rw)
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
            "stream": True,
        }
        if self._max_tokens is not None:
            body["max_tokens"] = self._max_tokens
        last_exc: Exception | None = None
        backoff = self._retry_backoff
        for attempt in range(1, self._max_retries + 1):
            log.info("nvidia request attempt %d/%d model=%s", attempt, self._max_retries, self._model)
            start = time.monotonic()
            try:
                async with self._pool.lease() as lease:
                    async with self._http.stream(
                        "POST", self._url,
                        headers={"Authorization": f"Bearer {lease.api_key}"},
                        json=body,
                    ) as r:
                        if r.status_code == 429:
                            await r.aclose()
                            retry_after = r.headers.get("Retry-After")
                            log.warning("nvidia 429 rate limited, attempt %d/%d (%.1fs)",
                                        attempt, self._max_retries, time.monotonic() - start)
                            lease.rate_limited(float(retry_after) if retry_after else None)
                            last_exc = NvidiaError("429 rate limited")
                            continue
                        if r.status_code in SERVER_ERROR_STATUSES:
                            body_text = (await r.aread())[:200]
                            lease.ok()  # server-side hiccup, not the key's fault
                            log.warning("nvidia %d server error, attempt %d/%d (%.1fs)",
                                        r.status_code, attempt, self._max_retries,
                                        time.monotonic() - start)
                            last_exc = NvidiaError(f"NVIDIA {r.status_code}: {body_text}")
                            if attempt < self._max_retries:
                                await self._sleep(backoff)
                                backoff = min(backoff * 2, self._retry_backoff_cap)
                            continue
                        if r.status_code >= 400:
                            body_text = (await r.aread())[:200]
                            lease.ok()  # not a rate-limit; don't cool the key
                            raise NvidiaError(f"NVIDIA {r.status_code}: {body_text}")
                        lease.ok()
                        content = await self._collect_stream(r)
                        log.info("nvidia request ok, attempt %d/%d (%.1fs)",
                                 attempt, self._max_retries, time.monotonic() - start)
                        return content
            except (httpx.UnsupportedProtocol, httpx.InvalidURL) as e:
                # httpx.UnsupportedProtocol subclasses TransportError, so without
                # this branch a URL that can never work was retried four times
                # with backoff and then reported as a transport failure — naming
                # neither the setting at fault nor the fix. The value itself is
                # NOT echoed: this fires precisely when someone has pasted an API
                # key into the endpoint, and an exception message is a log line.
                raise NvidiaError(
                    f"NVIDIA_BASE_URL is not a usable endpoint URL (missing the http:// or "
                    f"https:// scheme), so no request was sent. Fix NVIDIA_BASE_URL in "
                    f"~/.asc-pipeline/.env.") from e
            except CircuitOpen as e:
                raise NvidiaError(f"key pool exhausted: {e}") from e
            except httpx.TransportError as e:
                # A transport error raised because WE are tearing down — the shared
                # client was closed (aclose), or this task is being cancelled — is
                # not a real NVIDIA failure. Abort quietly: no scary log, no retry
                # against a dead client. This fires when a sibling stage halts while
                # manufacture is still streaming; langgraph spawns its own subtasks,
                # so cancelling the parent never reaches them — they only notice when
                # the shared httpx client closes underneath (is_closed, cancelling==0).
                task = asyncio.current_task()
                if self._http.is_closed or (task is not None and task.cancelling() > 0):
                    raise asyncio.CancelledError from e
                # repr(e), not str(e): httpx transport errors (ReadError, etc.)
                # frequently have an EMPTY str, which logs as a blank reason.
                log.warning("nvidia transport error, attempt %d/%d (%.1fs): %s",
                            attempt, self._max_retries, time.monotonic() - start, repr(e))
                last_exc = e
                if attempt < self._max_retries:
                    await self._sleep(backoff)
                    backoff = min(backoff * 2, self._retry_backoff_cap)
                continue
        raise NvidiaError(
            f"exhausted {self._max_retries} attempts: {last_exc!r}") from last_exc

    @staticmethod
    async def _collect_stream(r: httpx.Response) -> str:
        """Reassemble an OpenAI-compatible SSE stream (`data: {...}` lines,
        terminated by `data: [DONE]`) into the completed answer.

        A reasoning model (stepfun-ai/step-3.7-flash) streams its chain of
        thought in the separate `delta.reasoning_content` channel and the actual
        answer in `delta.content`. We keep only `content`; the thinking tokens
        are read off the socket (so the connection stays alive) and dropped on
        the floor — never concatenated, never returned, never stored.
        """
        chunks: list[str] = []
        async for line in r.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = line[len("data:"):].strip()
            if payload == "[DONE]":
                break
            try:
                choices = json.loads(payload)["choices"]
            except (json.JSONDecodeError, KeyError, AttributeError) as e:
                raise NvidiaError(f"unexpected stream chunk shape: {payload[:200]}") from e
            if not choices:
                continue  # terminal usage chunk carries "choices": [] and no delta
            piece = choices[0].get("delta", {}).get("content")  # reasoning_content is intentionally ignored
            if piece:
                chunks.append(piece)
        text = "".join(chunks).strip()
        if not text:
            raise NvidiaError("empty streamed completion")
        return text
