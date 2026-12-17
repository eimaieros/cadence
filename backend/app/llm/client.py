"""LLM providers.

Two implementations behind one protocol:

* `AnthropicProvider` -- real streaming calls over httpx, with exponential
  backoff plus jitter, and per-call token accounting.
* `ScriptedProvider` -- no network, no credentials. Used by the test suite and
  whenever no API key is configured, so `docker compose up` gives a working
  product on a laptop with nothing to sign up for.

The provider is chosen once at startup and injected, which is what makes the
tests deterministic: they assert on transport and persistence behaviour, not on
what a model happened to say that afternoon.

Both implement tool use (``supports_tools``). A provider without that attribute
is still a valid provider: the interview route simply never offers it tools,
which is what keeps a minimal test double to one method.

Cost note: prices are hardcoded estimates for accounting only. They feed the
recorded-spend guardrail, not an invoice or a hard reservation. Confirm current
prices at https://platform.claude.com/docs/en/about-claude/pricing before relying on
them.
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

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"

# (input $/Mtok, output $/Mtok)
PRICES: dict[str, tuple[float, float]] = {
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-opus-5-5": (4.0, 20.0),
    # Haiku 5.5 bills $0.10 / $0.50 up to a 100k-token prompt and $0.50 / $2.50
    # past it. The estimate takes the higher pair: it feeds a spend guardrail,
    # and a ceiling that trips early is the safe way for it to be wrong.
    "claude-haiku-5-5": (0.5, 2.5),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-haiku-4-5-20251001": (1.0, 5.0),
    "claude-opus-5": (5.0, 25.0),
}
# An unknown model must not look cheaper than the models we know. This feeds a
# spend guardrail, so overestimating an unrecognised ID is safer than quietly
# letting a more expensive model consume past the configured threshold.
_FALLBACK_PRICE = (5.0, 25.0)
_RETRYABLE_STATUS = {429, 500, 502, 503, 529}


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
    """Filled in as a stream is consumed; read after it completes."""

    text: str = ""
    usage: Usage = field(default_factory=Usage)
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    stop_reason: str | None = None


def _tool_call(block: dict, fragments: list[str]) -> ToolCallRequest:
    raw = "".join(fragments).strip()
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


class Provider(Protocol):
    name: str

    def stream(
        self, *, system: str, messages: list[dict], model: str, result: StreamResult
    ) -> AsyncIterator[str]: ...

    async def complete(self, *, system: str, messages: list[dict], model: str) -> tuple[str, Usage]: ...


# --------------------------------------------------------------------------
# Real provider
# --------------------------------------------------------------------------


class AnthropicProvider:
    name = "anthropic"
    supports_tools = True

    def __init__(self, api_key: str, timeout: float = 60.0, max_attempts: int = 4) -> None:
        self._api_key = api_key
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
        """Exponential with full jitter.

        Without jitter, every client that failed at the same moment retries at
        the same moment, and the recovering upstream gets knocked over again by
        a synchronised thundering herd.
        """
        return random.uniform(0, min(2**attempt, 16))

    @staticmethod
    def _retryable(exc: Exception) -> bool:
        if isinstance(exc, httpx.TransportError):
            return True
        if isinstance(exc, httpx.HTTPStatusError):
            return exc.response.status_code in _RETRYABLE_STATUS
        # A truncated upstream event before any token was emitted is safe to
        # retry; once chunks exist the stream path returns the partial result.
        return isinstance(exc, json.JSONDecodeError)

    async def stream(
        self,
        *,
        system: str,
        messages: list[dict],
        model: str,
        result: StreamResult,
        tools: list[dict] | None = None,
    ) -> AsyncIterator[str]:
        payload: dict = {
            "model": model,
            "max_tokens": settings.llm_max_tokens,
            "system": system,
            "messages": messages,
            "stream": True,
        }
        if tools:
            payload["tools"] = tools
        last_error: Exception | None = None

        for attempt in range(self._max_attempts):
            chunks: list[str] = []
            usage = Usage(model=model)
            # Tool calls stream as a block start plus JSON fragments, keyed by
            # the block's index; they are assembled when the message ends.
            calls: dict[int, tuple[dict, list[str]]] = {}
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
                            delta = event.get("delta", {})
                            if delta.get("type") == "input_json_delta":
                                entry = calls.get(event.get("index", -1))
                                if entry is not None:
                                    entry[1].append(str(delta.get("partial_json", "")))
                                continue
                            piece = delta.get("text", "")
                            if piece:
                                chunks.append(piece)
                                yield piece
                        elif etype == "content_block_start":
                            block = event.get("content_block", {})
                            if block.get("type") == "tool_use":
                                calls[event.get("index", len(calls))] = (block, [])
                        elif etype == "message_start":
                            u = event.get("message", {}).get("usage", {})
                            usage.input_tokens = u.get("input_tokens", 0)
                        elif etype == "message_delta":
                            u = event.get("usage", {})
                            usage.output_tokens = u.get("output_tokens", 0)
                            stop_reason = event.get("delta", {}).get("stop_reason") or stop_reason
                        elif etype == "error":
                            raise LLMError(str(event.get("error", "upstream error")))

                result.text = "".join(chunks)
                result.usage = usage
                result.tool_calls = [
                    _tool_call(block, fragments) for _, (block, fragments) in sorted(calls.items())
                ]
                result.stop_reason = stop_reason
                return
            except (httpx.HTTPStatusError, httpx.TransportError, json.JSONDecodeError) as exc:
                last_error = exc
                # Only retry if nothing was emitted yet. Once bytes have reached
                # the client, restarting would duplicate visible output --
                # a partial answer is better than a doubled one.
                if chunks:
                    # A half-streamed tool call is not a call anybody should run.
                    result.text = "".join(chunks)
                    result.usage = usage
                    result.tool_calls = []
                    return
                if not self._retryable(exc):
                    raise LLMError(
                        f"model stream rejected the request: {exc}"
                    ) from exc
                if attempt < self._max_attempts - 1:
                    await asyncio.sleep(self._backoff(attempt))
                    continue

        raise LLMError(f"model stream failed after {self._max_attempts} attempts: {last_error}")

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
                    raise LLMError(
                        f"model call rejected the request: {exc}"
                    ) from exc
                if attempt < self._max_attempts - 1:
                    await asyncio.sleep(self._backoff(attempt))

        raise LLMError(f"model call failed after {self._max_attempts} attempts: {last_error}")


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

_SCRIPTED_SCORE = {
    "overall": 68,
    "summary": (
        "You explain what you built clearly and you're comfortable talking about "
        "production constraints. Where you lose ground is specificity -- several "
        "answers described an approach without the numbers or outcome that would "
        "let an interviewer judge the scale you worked at."
    ),
    "dimensions": [
        {"name": "Technical depth", "score": 4, "note": "Comfortable below the framework layer, especially on failure modes."},
        {"name": "Structure", "score": 4, "note": "Answers had a clear beginning and end without rambling."},
        {"name": "Specificity", "score": 2, "note": "Claims about scale and impact mostly arrived without numbers attached."},
        {"name": "Trade-off reasoning", "score": 3, "note": "Named alternatives, but rarely said what each option cost."},
        {"name": "Communication", "score": 4, "note": "Plain language, and you corrected yourself out loud rather than bluffing."},
    ],
    "strengths": [
        "You described the failure mode before the happy path, which reads as production experience.",
        "You corrected an answer mid-sentence instead of defending it.",
    ],
    "gaps": [
        "Attach a number to every claim about scale -- users, requests, latency, or money.",
        "When you name an alternative approach, say what choosing it would have cost.",
        "Close each answer with the outcome. Several stopped at the method.",
    ],
}


class ScriptedProvider:
    """Deterministic provider used offline and in tests.

    Streams token by token with a small delay so the front end exercises the
    real streaming path rather than a special case -- an SSE bug that only
    appears against the real API is a bug you find in production.

    When offered tools it uses them the way the prompt asks, by fixed rules, so
    the tool path runs offline as well: it checks coverage before the first
    question (and searches the job description, when the session has one), and
    flags an answer that made its case without a single number, then asks for
    the number.
    """

    name = "scripted"
    supports_tools = True

    def __init__(self, delay: float = 0.02) -> None:
        self._delay = delay

    @staticmethod
    def _questions_asked(messages: list[dict]) -> int:
        # Tool-use turns carry a list of blocks; only text turns are questions.
        return sum(
            1 for m in messages if m.get("role") == "assistant" and isinstance(m.get("content"), str)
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
        if answer and not any(ch.isdigit() for ch in answer) and "flag_follow_up" in offered:
            topic = " ".join(answer.split()[:8])[:80]
            return [
                ToolCallRequest(
                    id=f"scripted-follow-up-{asked}",
                    name="flag_follow_up",
                    input={"topic": topic, "reason": "no_number"},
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
    ) -> AsyncIterator[str]:
        calls = self._plan_tools(messages, tools)
        if calls:
            result.text = ""
            result.tool_calls = calls
            result.stop_reason = "tool_use"
            result.usage = Usage(input_tokens=len(system) // 4, output_tokens=8, model=model)
            return

        text = self._pick_question(messages)
        emitted: list[str] = []
        for word in text.split(" "):
            piece = word + " "
            emitted.append(piece)
            yield piece
            if self._delay:
                await asyncio.sleep(self._delay)
        final = "".join(emitted).strip()
        result.text = final
        result.stop_reason = "end_turn"
        # Rough token estimate purely so the cost path is exercised end to end.
        result.usage = Usage(
            input_tokens=len(system) // 4,
            output_tokens=max(1, len(final) // 4),
            model=model,
        )

    async def complete(self, *, system: str, messages: list[dict], model: str) -> tuple[str, Usage]:
        payload = json.dumps(_SCRIPTED_SCORE)
        return payload, Usage(
            input_tokens=len(system) // 4, output_tokens=len(payload) // 4, model=model
        )


def build_provider() -> Provider:
    if settings.llm_enabled and settings.anthropic_api_key:
        return AnthropicProvider(settings.anthropic_api_key)
    return ScriptedProvider()
