"""The two interviewers: a model behind an API, and a script.

* `AnthropicProvider` streams from the Messages API over httpx.
* `ScriptedProvider` asks fixed questions, with no network and no key. The tests
  use it, and so does `docker compose up` on a laptop.

One is chosen when the app starts. Both can use tools (``supports_tools``); a
provider without that attribute is never offered any.

Prices are estimates that feed the spend limit, not an invoice. The current
ones: https://platform.claude.com/docs/en/about-claude/pricing
"""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from app.config import settings
from app.llm.counting import has_number, quote, scorecard

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"

# (input $/Mtok, output $/Mtok)
PRICES: dict[str, tuple[float, float]] = {
    "claude-fable-5-2": (8.0, 40.0),
    "claude-sonnet-5-6": (2.0, 10.0),
    "claude-opus-5-6": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-opus-5-5": (4.0, 20.0),
    # $0.10 / $0.50 up to a 100k-token prompt, $0.50 / $2.50 past it. Counted as
    # the second, always.
    "claude-haiku-5-5": (0.5, 2.5),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-haiku-4-5-20251001": (1.0, 5.0),
    "claude-opus-5": (5.0, 25.0),
}
# For a model that isn't in the table: the dearest on the price list. It may
# stop an interview early, never late.
_FALLBACK_PRICE = (15.0, 75.0)
_RETRYABLE_STATUS = {429, 500, 502, 503, 529}
# The same failures, when they come as an event inside a stream that began well.
_RETRYABLE_EVENTS = {"rate_limit_error", "api_error", "overloaded_error"}
# Somebody is looking at an empty page. If the API asks for more than this, say
# that it failed instead.
_LONGEST_WAIT = 20.0
# To count what was streamed until the API says how many tokens it was.
_CHARS_PER_TOKEN = 4
_THINKING = {"thinking", "redacted_thinking"}


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    in_price, out_price = PRICES.get(model, _FALLBACK_PRICE)
    return (input_tokens / 1_000_000) * in_price + (output_tokens / 1_000_000) * out_price


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""

    @property
    def cost_usd(self) -> float:
        return estimate_cost(self.model, self.input_tokens, self.output_tokens)


@dataclass
class ToolCallRequest:
    """One tool call as the model asked for it, before anything validates it.

    ``input`` is None when the streamed JSON did not parse into an object; the
    call still needs an answer, and validation turns it into an error result.
    """

    id: str
    name: str
    input: dict | None
    raw: str = ""


@dataclass
class StreamResult:
    """Filled in while a stream is read.

    ``usage`` is kept up to date on the way, for whoever stops reading halfway:
    those tokens are paid for as well. The rest is there when it ends.
    """

    text: str = ""
    usage: Usage = field(default_factory=Usage)
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    # The message block by block, to go back with the tool results. The API wants
    # what the model thought back as it came, even where it came empty.
    content: list[dict] = field(default_factory=list)
    stop_reason: str | None = None


def _tool_call(block: dict, raw: str) -> ToolCallRequest:
    raw = raw.strip()
    try:
        # An empty input streams as no fragments at all.
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        parsed = None
    return ToolCallRequest(
        id=str(block.get("id", "")),
        name=str(block.get("name", "")),
        input=parsed if isinstance(parsed, dict) else None,
        raw=raw,
    )


class LLMError(Exception):
    """Upstream model failure that survived retries."""


class _StreamError(Exception):
    """An `error` event in a stream that had started with a 200."""

    def __init__(self, error: object) -> None:
        super().__init__(str(error))
        self.type = error.get("type") if isinstance(error, dict) else None


def _finish(result: StreamResult, blocks: dict[int, dict], inputs: dict[int, str]) -> None:
    """The blocks of a stream that ended well, as a message and its calls."""
    for index, block in sorted(blocks.items()):
        if block.get("type") == "tool_use":
            call = _tool_call(block, inputs.get(index, ""))
            result.tool_calls.append(call)
            block["input"] = call.input or {}
        elif block.get("type") == "text" and not block.get("text"):
            continue  # an empty text is the one thing the API won't take back
        result.content.append(block)


class Provider(Protocol):
    name: str

    def stream(
        self, *, system: str, messages: list[dict], model: str, result: StreamResult
    ) -> AsyncIterator[str]: ...

    async def complete(
        self, *, system: str, messages: list[dict], model: str
    ) -> tuple[str, Usage]: ...


# --------------------------------------------------------------------------
# Real provider
# --------------------------------------------------------------------------


class AnthropicProvider:
    name = "anthropic"
    supports_tools = True

    def __init__(self, api_key: str, timeout: float = 60.0, max_attempts: int = 4) -> None:
        self._max_attempts = max_attempts
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=10.0),
            headers={
                "x-api-key": api_key,
                "anthropic-version": API_VERSION,
                "content-type": "application/json",
            },
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    @staticmethod
    def _backoff(attempt: int) -> float:
        """Exponential, with jitter: clients that failed together mustn't come
        back together."""
        return random.uniform(0, min(2**attempt, 16))

    def _wait(self, attempt: int, exc: Exception) -> float:
        """Seconds until the next attempt: what the API asked for, if it did."""
        if isinstance(exc, httpx.HTTPStatusError):
            asked = exc.response.headers.get("retry-after", "")
            if asked.isdigit():
                return float(asked)
        return self._backoff(attempt)

    @staticmethod
    def _retryable(exc: Exception) -> bool:
        if isinstance(exc, httpx.TransportError):
            return True
        if isinstance(exc, httpx.HTTPStatusError):
            return exc.response.status_code in _RETRYABLE_STATUS
        if isinstance(exc, _StreamError):
            return exc.type in _RETRYABLE_EVENTS
        return isinstance(exc, json.JSONDecodeError)  # an event cut in half

    async def stream(
        self,
        *,
        system: str,
        messages: list[dict],
        model: str,
        result: StreamResult,
        tools: list[dict] | None = None,
        may_call: bool = True,
    ) -> AsyncIterator[str]:
        payload: dict = {
            "model": model,
            "max_tokens": settings.llm_max_tokens,
            "system": system,
            "messages": messages,
            "stream": True,
        }
        if settings.llm_effort:
            payload["output_config"] = {"effort": settings.llm_effort}
        if tools:
            payload["tools"] = tools
            if not may_call:
                payload["tool_choice"] = {"type": "none"}
        last_error: Exception | None = None

        for attempt in range(self._max_attempts):
            chunks: list[str] = []
            usage = result.usage = Usage(model=model)
            written = 0
            # By the block's index. The input of a tool call comes as pieces of
            # JSON, which only parse once they are all there.
            blocks: dict[int, dict] = {}
            inputs: dict[int, str] = {}
            stop_reason: str | None = None
            try:
                async with self._client.stream("POST", API_URL, json=payload) as response:
                    if response.status_code in _RETRYABLE_STATUS:
                        await response.aread()
                        raise httpx.HTTPStatusError(
                            f"retryable upstream status {response.status_code}",
                            request=response.request,
                            response=response,
                        )
                    response.raise_for_status()

                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if not raw:
                            continue
                        event = json.loads(raw)
                        etype = event.get("type")

                        if etype == "content_block_delta":
                            index = event.get("index", 0)
                            block = blocks.setdefault(index, {"type": "text", "text": ""})
                            delta = event.get("delta", {})
                            kind = delta.get("type")
                            if kind == "text_delta":
                                piece = delta.get("text", "")
                                written += len(piece)
                                block["text"] = block.get("text", "") + piece
                            elif kind == "input_json_delta":
                                piece = ""
                                fragment = delta.get("partial_json", "")
                                written += len(fragment)
                                inputs[index] = inputs.get(index, "") + fragment
                            else:
                                piece = ""
                                if kind == "thinking_delta":
                                    block["thinking"] = (
                                        block.get("thinking", "") + delta["thinking"]
                                    )
                                elif kind == "signature_delta":
                                    block["signature"] = delta["signature"]
                            usage.output_tokens = max(
                                usage.output_tokens, written // _CHARS_PER_TOKEN
                            )
                            if piece:
                                chunks.append(piece)
                                yield piece
                        elif etype == "content_block_start":
                            block = dict(event.get("content_block", {}))
                            blocks[event.get("index", len(blocks))] = block
                            if block.get("type") in _THINKING:
                                # It is paid for, and how long it was is only
                                # said at the end. Until then, the most it can be.
                                usage.output_tokens = settings.llm_max_tokens
                        elif etype == "message_start":
                            u = event.get("message", {}).get("usage", {})
                            usage.input_tokens = u.get("input_tokens", 0)
                        elif etype == "message_delta":
                            u = event.get("usage", {})
                            usage.output_tokens = u.get("output_tokens", usage.output_tokens)
                            stop_reason = event.get("delta", {}).get("stop_reason") or stop_reason
                        elif etype == "error":
                            raise _StreamError(event.get("error", "upstream error"))

                result.text = "".join(chunks)
                _finish(result, blocks, inputs)
                result.stop_reason = stop_reason
                return
            except (
                httpx.HTTPStatusError,
                httpx.TransportError,
                json.JSONDecodeError,
                _StreamError,
            ) as exc:
                last_error = exc
                # The reader has seen part of it. Starting again would show it
                # twice, so what there is stays, without a tool call cut short.
                if chunks:
                    result.text = "".join(chunks)
                    return
                if not self._retryable(exc):
                    raise LLMError(f"model stream rejected the request: {exc}") from exc
                wait = self._wait(attempt, exc)
                if attempt == self._max_attempts - 1 or wait > _LONGEST_WAIT:
                    break
                await asyncio.sleep(wait)

        raise LLMError(f"model stream failed after {attempt + 1} attempts: {last_error}")

    async def complete(self, *, system: str, messages: list[dict], model: str) -> tuple[str, Usage]:
        payload = {
            "model": model,
            "max_tokens": settings.llm_max_tokens,
            "system": system,
            "messages": messages,
        }
        last_error: Exception | None = None

        for attempt in range(self._max_attempts):
            try:
                response = await self._client.post(API_URL, json=payload)
                if response.status_code in _RETRYABLE_STATUS:
                    raise httpx.HTTPStatusError(
                        f"retryable upstream status {response.status_code}",
                        request=response.request,
                        response=response,
                    )
                response.raise_for_status()
                try:
                    body = response.json()
                except json.JSONDecodeError as exc:
                    raise LLMError("model returned an invalid JSON response") from exc
                if not isinstance(body, dict):
                    raise LLMError("model returned an unexpected response shape")
                content = body.get("content")
                u = body.get("usage", {})
                if not isinstance(content, list) or not isinstance(u, dict):
                    raise LLMError("model returned an unexpected response shape")

                pieces: list[str] = []
                for block in content:
                    if not isinstance(block, dict):
                        raise LLMError("model returned an unexpected response shape")
                    if block.get("type") == "text":
                        piece = block.get("text")
                        if not isinstance(piece, str):
                            raise LLMError("model returned an unexpected response shape")
                        pieces.append(piece)

                input_tokens = u.get("input_tokens", 0)
                output_tokens = u.get("output_tokens", 0)
                if (
                    not isinstance(input_tokens, int)
                    or isinstance(input_tokens, bool)
                    or input_tokens < 0
                    or not isinstance(output_tokens, int)
                    or isinstance(output_tokens, bool)
                    or output_tokens < 0
                ):
                    raise LLMError("model returned an unexpected response shape")

                text = "".join(pieces)
                return text, Usage(
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    model=model,
                )
            except (httpx.HTTPStatusError, httpx.TransportError) as exc:
                last_error = exc
                if not self._retryable(exc):
                    raise LLMError(f"model call rejected the request: {exc}") from exc
                wait = self._wait(attempt, exc)
                if attempt == self._max_attempts - 1 or wait > _LONGEST_WAIT:
                    break
                await asyncio.sleep(wait)

        raise LLMError(f"model call failed after {attempt + 1} attempts: {last_error}")


# --------------------------------------------------------------------------
# Offline provider
# --------------------------------------------------------------------------

_QUESTION_BANK = [
    "Walk me through a system you've shipped that had real users on it. What was "
    "the hardest constraint you were working under?",
    "You mentioned that setup -- where would it break first if traffic went up "
    "ten times overnight, and how would you know?",
    "Tell me about a bug that took you far too long to find. What was the actual "
    "cause, and what did you change afterwards so it couldn't happen again?",
    "How do you decide when a piece of code is worth abstracting versus leaving "
    "duplicated? Give me a case where you got that call wrong.",
    "Describe a time you disagreed with someone on a technical decision. What did "
    "you do, and what happened?",
    "Last one: what's something in your current stack you think is a mistake, and "
    "what would you replace it with?",
]


class ScriptedProvider:
    """Fixed questions, a word at a time, like the real one sends them.

    It uses the tools by fixed rules: coverage before the first question, and a
    search of the job description if there is one. An answer without a number gets
    flagged, and then asked for one. The scorecard comes from counting.
    """

    name = "scripted"
    supports_tools = True

    def __init__(self, delay: float = 0.02) -> None:
        self._delay = delay

    @staticmethod
    def _questions_asked(messages: list[dict]) -> int:
        # Tool-use turns carry a list of blocks; only text turns are questions.
        return sum(
            1
            for m in messages
            if m.get("role") == "assistant" and isinstance(m.get("content"), str)
        )

    @staticmethod
    def _last_answer(messages: list[dict]) -> str | None:
        """The candidate's latest answer, if the last question has one."""
        for i in range(len(messages) - 1, 0, -1):
            m = messages[i]
            if m.get("role") == "assistant" and isinstance(m.get("content"), str):
                return None
            if m.get("role") == "user" and isinstance(m.get("content"), str):
                return m["content"]
        return None

    @staticmethod
    def _flagged_topic(messages: list[dict]) -> str | None:
        """The topic flagged in the tool round that just finished, if any."""
        if len(messages) < 2 or not isinstance(messages[-2].get("content"), list):
            return None
        for block in messages[-2]["content"]:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("name") == "flag_follow_up"
            ):
                topic = block.get("input", {}).get("topic")
                return topic if isinstance(topic, str) else None
        return None

    def _plan_tools(self, messages: list[dict], tools: list[dict] | None) -> list[ToolCallRequest]:
        if not tools or (messages and isinstance(messages[-1].get("content"), list)):
            return []
        offered = {t.get("name") for t in tools}
        asked = self._questions_asked(messages)
        if asked == 0:
            calls = []
            if "get_coverage" in offered:
                calls.append(ToolCallRequest(id="scripted-coverage", name="get_coverage", input={}))
            # With a job description on the session, look up what it says about
            # the role before the first question. The query is the interview's
            # configuration line, which the server wrote.
            first = messages[0].get("content") if messages else None
            if "search_job_description" in offered and isinstance(first, str) and first.strip():
                calls.append(
                    ToolCallRequest(
                        id="scripted-search",
                        name="search_job_description",
                        input={"query": " ".join(first.split())[:200], "k": 3},
                    )
                )
            return calls
        answer = self._last_answer(messages)
        if answer and not has_number(answer) and "flag_follow_up" in offered:
            return [
                ToolCallRequest(
                    id=f"scripted-follow-up-{asked}",
                    name="flag_follow_up",
                    input={"topic": quote(answer, 80), "reason": "no_number"},
                )
            ]
        return []

    def _pick_question(self, messages: list[dict]) -> str:
        topic = self._flagged_topic(messages)
        if topic:
            return (
                f'Before we move on -- you said "{topic}". What number would you put on '
                f"that: users, requests, latency or money?"
            )
        asked = self._questions_asked(messages)
        if asked >= len(_QUESTION_BANK):
            return "That's everything I wanted to cover. Thanks -- end the session to see your scorecard."
        return _QUESTION_BANK[asked]

    async def stream(
        self,
        *,
        system: str,
        messages: list[dict],
        model: str,
        result: StreamResult,
        tools: list[dict] | None = None,
        may_call: bool = True,
    ) -> AsyncIterator[str]:
        calls = self._plan_tools(messages, tools) if may_call else []
        if calls:
            result.tool_calls = calls
            result.content = [
                {"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls
            ]
            result.stop_reason = "tool_use"
            result.usage = Usage(input_tokens=len(system) // 4, output_tokens=8, model=model)
            return

        # Made-up token counts, so that the cost is worked out offline too.
        usage = result.usage = Usage(input_tokens=len(system) // 4, model=model)
        text = self._pick_question(messages)
        written = 0
        for word in text.split(" "):
            written += len(word) + 1
            usage.output_tokens = max(1, (written - 1) // 4)
            yield word + " "
            if self._delay:
                await asyncio.sleep(self._delay)
        result.text = text
        result.stop_reason = "end_turn"

    async def complete(self, *, system: str, messages: list[dict], model: str) -> tuple[str, Usage]:
        # The transcript: one turn to a line, as render_transcript writes it.
        turns = [json.loads(t) for t in messages[0]["content"].split("\n") if t.startswith("{")]
        payload = json.dumps(scorecard([t["text"] for t in turns if t["speaker"] == "candidate"]))
        return payload, Usage(
            input_tokens=len(system) // 4, output_tokens=len(payload) // 4, model=model
        )


def build_provider() -> Provider:
    if settings.llm_enabled and settings.anthropic_api_key:
        return AnthropicProvider(settings.anthropic_api_key)
    return ScriptedProvider()
