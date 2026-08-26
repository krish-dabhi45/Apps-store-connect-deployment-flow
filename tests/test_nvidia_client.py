"""Offline tests for NvidiaClient against a mock streaming transport."""

import asyncio
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.generation.llm.nvidia_client import NvidiaClient, NvidiaError
from asc_pipeline.generation.llm.pool import KeyPool


def sse(*deltas: str, done: bool = True) -> bytes:
    body = "".join(
        f'data: {{"choices":[{{"delta":{{"content":{d!r}}}}}]}}\n\n'.replace("'", '"')
        for d in deltas
    )
    if done:
        body += "data: [DONE]\n\n"
    return body.encode()


class FakeSleep:
    def __init__(self):
        self.calls = []

    async def sleep(self, d):
        self.calls.append(d)


def make_client(handler, **kw):
    pool = KeyPool(["KEY_A"], rpm=40)
    sleeper = FakeSleep()
    client = NvidiaClient(pool, "https://mock/v1", "some/model",
                          transport=httpx.MockTransport(handler),
                          sleep=sleeper.sleep, **kw)
    return client, sleeper


def test_streams_and_reassembles_content():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse("Fast ", "photo ", "editor"))

    client, _ = make_client(handler)

    async def run():
        out = await client.generate("sys", "user")
        await client.aclose()
        return out

    assert asyncio.run(run()) == "Fast photo editor"


def test_stream_flag_and_max_tokens_are_sent():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, content=sse("ok"))

    client, _ = make_client(handler, max_tokens=2048)

    asyncio.run(client.generate("sys", "user"))
    asyncio.run(client.aclose())
    assert seen["body"]["stream"] is True
    assert seen["body"]["max_tokens"] == 2048


def test_429_then_success_reroutes_without_cooling_key():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, content=sse("ok"))

    client, sleeper = make_client(handler)

    async def run():
        out = await client.generate("sys", "user")
        await client.aclose()
        return out

    assert asyncio.run(run()) == "ok"
    assert calls["n"] == 2


def test_transport_error_retries_with_doubling_backoff_then_succeeds():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ReadTimeout("boom", request=request)
        return httpx.Response(200, content=sse("ok"))

    client, sleeper = make_client(handler, retry_backoff_seconds=2.0, retry_backoff_cap_seconds=30.0)

    async def run():
        out = await client.generate("sys", "user")
        await client.aclose()
        return out

    assert asyncio.run(run()) == "ok"
    assert calls["n"] == 3
    assert sleeper.calls == [2.0, 4.0]  # doubles each transport-error retry, none after final success


def test_exhausts_retries_raises_nvidia_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("boom", request=request)

    client, sleeper = make_client(handler, max_retries=3, retry_backoff_seconds=1.0, retry_backoff_cap_seconds=5.0)

    async def run():
        try:
            await client.generate("sys", "user")
            assert False, "expected NvidiaError"
        except NvidiaError as e:
            assert "exhausted 3 attempts" in str(e)
        await client.aclose()

    asyncio.run(run())
    # backoff sleeps only BETWEEN attempts: 2 sleeps for 3 attempts, capped at 5.0
    assert sleeper.calls == [1.0, 2.0]


def test_5xx_retries_with_backoff_then_succeeds():
    """A transient NVIDIA 500/503 is retried like the ASC client retries Apple
    5xx — not raised immediately the way a 4xx is."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(500, json={"message": "Failed to generate completions"})
        return httpx.Response(200, content=sse("ok"))

    client, sleeper = make_client(handler, retry_backoff_seconds=2.0, retry_backoff_cap_seconds=30.0)

    async def run():
        out = await client.generate("sys", "user")
        await client.aclose()
        return out

    assert asyncio.run(run()) == "ok"
    assert calls["n"] == 3
    assert sleeper.calls == [2.0, 4.0]  # doubling backoff between 5xx retries, none after success


def test_5xx_exhausts_retries_raises_nvidia_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"message": "unavailable"})

    client, sleeper = make_client(handler, max_retries=3, retry_backoff_seconds=1.0,
                                  retry_backoff_cap_seconds=5.0)

    async def run():
        try:
            await client.generate("sys", "user")
            assert False, "expected NvidiaError"
        except NvidiaError as e:
            assert "exhausted 3 attempts" in str(e)
            assert "503" in str(e)
        await client.aclose()

    asyncio.run(run())
    assert sleeper.calls == [1.0, 2.0]  # 2 sleeps across 3 attempts


def test_4xx_raises_immediately_without_retry():
    """A non-429 client error is the request's own fault; retrying cannot help,
    so it is raised at once with no backoff (distinct from the 5xx path)."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, json={"message": "bad request"})

    client, sleeper = make_client(handler, max_retries=4)

    async def run():
        try:
            await client.generate("sys", "user")
            assert False, "expected NvidiaError"
        except NvidiaError as e:
            assert "NVIDIA 400" in str(e)
        await client.aclose()

    asyncio.run(run())
    assert calls["n"] == 1        # no retry on a 4xx
    assert sleeper.calls == []    # no backoff


def test_reasoning_content_deltas_are_dropped():
    """stepfun-ai/step-3.7-flash streams chain-of-thought in delta.reasoning_content
    and the answer in delta.content. Only the answer must survive — thinking
    tokens are read off the socket and discarded, never folded into the result."""
    stream = (
        b'data: {"choices":[{"delta":{"reasoning_content":"Let me think... the name is "}}]}\n\n'
        b'data: {"choices":[{"delta":{"reasoning_content":"probably a scanner app."}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"{\\"name\\":"}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"\\"QR Scanner\\"}"}}]}\n\n'
        b'data: [DONE]\n\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=stream)

    client, _ = make_client(handler)

    async def run():
        out = await client.generate("sys", "user")
        await client.aclose()
        return out

    result = asyncio.run(run())
    assert result == '{"name":"QR Scanner"}'      # answer only
    assert "think" not in result and "scanner app" not in result  # no thinking leaked in


def test_terminal_usage_chunk_with_empty_choices_is_skipped():
    """NVIDIA ends the stream with a usage chunk whose "choices" is [] —
    observed live with stepfun-ai/step-3.7-flash. Must be skipped, not indexed."""
    usage_chunk = (b'data: {"id":"chatcmpl-x","object":"chat.completion.chunk",'
                   b'"choices":[],"usage":{"prompt_tokens":1190,"total_tokens":12263}}\n\n')

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse("Fast ", "editor", done=False)
                              + usage_chunk + b"data: [DONE]\n\n")

    client, _ = make_client(handler)

    async def run():
        out = await client.generate("sys", "user")
        await client.aclose()
        return out

    assert asyncio.run(run()) == "Fast editor"


def test_empty_stream_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse(done=True))

    client, _ = make_client(handler)

    async def run():
        try:
            await client.generate("sys", "user")
            assert False, "expected NvidiaError for empty completion"
        except NvidiaError as e:
            assert "empty streamed completion" in str(e)
        await client.aclose()

    asyncio.run(run())


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")


def test_zero_request_timeout_disables_read_timeout_but_keeps_connect():
    """request_timeout<=0 => wait as long as the model needs (no read timeout),
    while an unreachable endpoint still fails fast via the connect timeout."""
    client, _ = make_client(lambda r: httpx.Response(200, content=sse("x")),
                            request_timeout=0)
    t = client._http.timeout
    assert t.read is None and t.write is None and t.pool is None, t
    assert t.connect == 15.0, t

    client2, _ = make_client(lambda r: httpx.Response(200, content=sse("x")),
                             request_timeout=180)
    assert client2._http.timeout.read == 180, client2._http.timeout


if __name__ == "__main__":
    test_zero_request_timeout_disables_read_timeout_but_keeps_connect()
    print("OK: zero timeout waits indefinitely, connect stays bounded")
