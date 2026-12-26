"""When a call to the model API is tried again, and what it is known to cost."""

from __future__ import annotations

import json

import httpx
import pytest

from app.config import settings
from app.llm import client as llm_client
from app.llm.client import API_URL, AnthropicProvider, LLMError, StreamResult

pytestmark = pytest.mark.asyncio


class StubClient:
    def __init__(self, responses: list[httpx.Response]) -> None:
        self.responses = responses
        self.calls = 0

    async def post(self, *_args, **_kwargs) -> httpx.Response:
        response = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        return response


def response(status: int, **kwargs) -> httpx.Response:
    return httpx.Response(
        status,
        request=httpx.Request("POST", API_URL),
        **kwargs,
    )


def provider_with(client: StubClient, attempts: int = 4) -> AnthropicProvider:
    provider = object.__new__(AnthropicProvider)
    provider._max_attempts = attempts
    provider._client = client
    provider._backoff = lambda _attempt: 0
    return provider


async def test_non_retryable_auth_failure_is_attempted_once():
    client = StubClient([response(401, json={"error": "invalid key"})])
    provider = provider_with(client)

    with pytest.raises(LLMError):
        await provider.complete(system="x", messages=[], model="test-model")
    assert client.calls == 1, "a bad key will not become valid after backoff"


async def test_rate_limit_is_retried_before_any_output():
    client = StubClient(
        [
            response(429, json={"error": "slow down"}),
            response(
                200,
                json={
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 2, "output_tokens": 1},
                },
            ),
        ]
    )
    provider = provider_with(client, attempts=2)

    text, usage = await provider.complete(system="x", messages=[], model="test-model")
    assert text == "ok"
    assert usage.input_tokens == 2
    assert client.calls == 2


async def test_invalid_success_bodies_become_provider_errors():
    bad_responses = [
        response(200, content=b"not json"),
        response(200, json=[]),
        response(200, json={"content": ["not-a-block"], "usage": {}}),
        response(
            200,
            json={
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": -1, "output_tokens": 1},
            },
        ),
    ]

    for bad_response in bad_responses:
        provider = provider_with(StubClient([bad_response]))
        with pytest.raises(LLMError):
            await provider.complete(system="x", messages=[], model="test-model")


# --- Streams --------------------------------------------------------------

STARTED = {"type": "message_start", "message": {"usage": {"input_tokens": 900}}}
OVERLOADED = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
ENDED = {
    "type": "message_delta",
    "delta": {"stop_reason": "end_turn"},
    "usage": {"output_tokens": 7},
}


def text(piece: str) -> dict:
    return {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": piece},
    }


def streaming(
    *answers: list[dict] | httpx.Response,
) -> tuple[AnthropicProvider, list[httpx.Request]]:
    """The real provider in front of an API that gives these answers in turn."""
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        given = answers[len(seen) - 1]
        if isinstance(given, httpx.Response):
            return given
        return httpx.Response(200, text="".join(f"data: {json.dumps(e)}\n\n" for e in given))

    provider = AnthropicProvider("test-key")
    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    provider._backoff = lambda _attempt: 0
    return provider, seen


async def ask(provider: AnthropicProvider, result: StreamResult) -> list[str]:
    return [
        piece async for piece in provider.stream(system="s", messages=[], model="m", result=result)
    ]


async def test_an_overload_inside_a_stream_is_retried_before_any_output():
    """The API can answer 200 and then say, as an event, what a 529 says."""
    provider, seen = streaming([STARTED, OVERLOADED], [STARTED, text("Why?"), ENDED])
    result = StreamResult()
    assert await ask(provider, result) == ["Why?"]
    assert len(seen) == 2
    assert (result.usage.input_tokens, result.usage.output_tokens) == (900, 7)


async def test_after_the_first_word_it_keeps_what_there_is():
    provider, seen = streaming([STARTED, text("Tell me "), OVERLOADED])
    result = StreamResult()
    assert await ask(provider, result) == ["Tell me "]
    assert result.text == "Tell me "
    assert len(seen) == 1


async def test_a_refused_request_inside_a_stream_is_not_retried():
    refused = {"type": "error", "error": {"type": "invalid_request_error", "message": "no"}}
    provider, seen = streaming([STARTED, refused])
    with pytest.raises(LLMError):
        await ask(provider, StreamResult())
    assert len(seen) == 1


async def test_it_waits_as_long_as_the_api_asks(monkeypatch):
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(llm_client.asyncio, "sleep", sleep)
    provider, _ = streaming(
        httpx.Response(429, headers={"retry-after": "3"}), [STARTED, text("Why?"), ENDED]
    )
    assert await ask(provider, StreamResult()) == ["Why?"]
    assert waits == [3.0]


async def test_it_gives_up_if_the_api_asks_for_a_minute():
    provider, seen = streaming(httpx.Response(429, headers={"retry-after": "60"}))
    with pytest.raises(LLMError):
        await ask(provider, StreamResult())
    assert len(seen) == 1


async def test_the_cost_is_known_halfway():
    """For whoever stops reading. The API only counts the output at the end."""
    provider, _ = streaming([STARTED, text("Tell me about the last outage."), ENDED])
    result = StreamResult()
    pieces = provider.stream(system="s", messages=[], model="m", result=result)
    await anext(pieces)
    await pieces.aclose()
    assert result.usage.input_tokens == 900
    assert 5 <= result.usage.output_tokens <= 10


async def test_leaving_while_it_thinks_is_counted_as_the_most_it_can_think():
    """Thinking is paid for, and nothing says how long it was until the end."""
    thinking = {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "thinking", "thinking": "", "signature": ""},
    }
    question = {**text("Why?"), "index": 1}
    provider, _ = streaming(*[[STARTED, thinking, question, ENDED]] * 2)
    result = StreamResult()
    pieces = provider.stream(system="s", messages=[], model="m", result=result)
    await anext(pieces)
    await pieces.aclose()
    assert result.usage.output_tokens == settings.llm_max_tokens

    stayed = StreamResult()
    assert await ask(provider, stayed) == ["Why?"]
    assert stayed.usage.output_tokens == 7


async def test_how_much_it_thinks_is_only_sent_if_it_is_set(monkeypatch):
    provider, seen = streaming(*[[STARTED, text("Why?"), ENDED]] * 2)
    for effort in ("low", None):
        monkeypatch.setattr(settings, "llm_effort", effort)
        await ask(provider, StreamResult())
    first, second = (json.loads(r.content) for r in seen)
    assert first["output_config"] == {"effort": "low"}
    assert "output_config" not in second
