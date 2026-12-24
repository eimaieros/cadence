"""Interview routes, including the one that streams the next question.

The stream is a POST read with `fetch`, not a GET read with `EventSource`.
`EventSource` can't send an `Authorization` header, so the token would have to
go in the URL and end up in every log on the way. And the next question changes
the interview and costs money: a browser or a proxy may repeat a GET.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import desc, func, select, update

from app.config import settings
from app.deps import CurrentUser, DbSession, OwnedSession
from app.llm.client import LLMError, StreamResult, Usage
from app.llm.prompts import interviewer_context, interviewer_system
from app.llm.scoring import ScoringError, score_transcript
from app.llm.tools import (
    MAX_CALLS_PER_ROUND,
    MAX_TOOL_ROUNDS,
    ToolContext,
    ToolOutcome,
    run_tool,
    tool_specs,
)
from app.models import InterviewSession, Scorecard, SessionStatus, Speaker, ToolCall, Turn
from app.ratelimit import session_create_limit, stream_limit
from app.retrieval.store import has_job_description, make_search, store_job_description
from app.schemas import (
    AnswerCreate,
    CostState,
    ScorecardOut,
    SessionCreate,
    SessionDetail,
    SessionSummary,
    ToolCallOut,
    TurnOut,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/sessions", tags=["sessions"])

MAX_QUESTIONS = 6


def _advisory_key(session_id) -> int:
    """Stable signed 64-bit key for PostgreSQL's transaction advisory lock."""
    return int.from_bytes(
        hashlib.blake2b(session_id.bytes, digest_size=8).digest(),
        byteorder="big",
        signed=True,
    )


async def _lock_session(db, session_id) -> None:
    """One change to an interview at a time, in any worker.

    The lock goes with the transaction. ``try``, because a 409 now is more use
    than waiting behind a model for as long as it takes.
    """
    locked = await db.scalar(select(func.pg_try_advisory_xact_lock(_advisory_key(session_id))))
    if not locked:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Another operation is already running for this session.",
        )


async def _add_cost(session_id, cost_usd: float) -> None:
    """Record money that was spent, whatever happens to the request."""
    from app.db import SessionFactory

    async with SessionFactory() as write, write.begin():
        await write.execute(
            update(InterviewSession)
            .where(InterviewSession.id == session_id)
            .values(cost_usd=InterviewSession.cost_usd + cost_usd)
        )


def _sse(event: str, data: dict) -> str:
    """One Server-Sent Event. The blank line is what ends it."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _build_messages(turns: list[Turn]) -> list[dict]:
    """The turns as the model's messages. What the candidate wrote is only ever
    in a user message, never in the system prompt."""
    return [
        {
            "role": "assistant" if t.speaker == Speaker.interviewer else "user",
            "content": t.content,
        }
        for t in turns
    ]


# --------------------------------------------------------------------------
# CRUD
# --------------------------------------------------------------------------


@router.post(
    "",
    response_model=SessionSummary,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(session_create_limit)],
)
async def create_session(
    payload: SessionCreate, user: CurrentUser, db: DbSession
) -> InterviewSession:
    session = InterviewSession(
        user_id=user.id,
        role_title=payload.role_title,
        focus_areas=payload.focus_areas,
        seniority=payload.seniority,
    )
    db.add(session)
    await db.flush()
    if payload.job_description:
        # In the session's transaction: both exist, or neither.
        await store_job_description(db, session.id, payload.job_description)
    return session


@router.get("", response_model=list[SessionSummary])
async def list_sessions(
    user: CurrentUser,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[InterviewSession]:
    stmt = (
        select(InterviewSession)
        .where(InterviewSession.user_id == user.id)
        .order_by(desc(InterviewSession.created_at))
        .limit(limit)
        .offset(offset)
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


@router.get("/{session_id}", response_model=SessionDetail)
async def get_session(session: OwnedSession, db: DbSession) -> InterviewSession:
    await db.refresh(session, attribute_names=["turns", "scorecard"])
    return session


@router.delete("/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(session: OwnedSession, db: DbSession) -> None:
    await _lock_session(db, session.id)
    await db.delete(session)


@router.get("/{session_id}/tool-calls", response_model=list[ToolCallOut])
async def list_tool_calls(session: OwnedSession, db: DbSession) -> list[ToolCall]:
    """What the interviewer looked up in this session, oldest first."""
    stmt = (
        select(ToolCall)
        .where(ToolCall.session_id == session.id)
        .order_by(ToolCall.turn_index, ToolCall.round, ToolCall.created_at)
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


@router.get("/{session_id}/cost", response_model=CostState)
async def get_cost(session: OwnedSession) -> CostState:
    ceiling = settings.session_cost_ceiling_usd
    return CostState(
        spent_usd=round(session.cost_usd, 6),
        ceiling_usd=ceiling,
        remaining_usd=round(max(0.0, ceiling - session.cost_usd), 6),
    )


# --------------------------------------------------------------------------
# Conversation
# --------------------------------------------------------------------------


@router.post("/{session_id}/answers", response_model=TurnOut, status_code=status.HTTP_201_CREATED)
async def submit_answer(payload: AnswerCreate, session: OwnedSession, db: DbSession) -> Turn:
    await _lock_session(db, session.id)
    await db.refresh(session, attribute_names=["status"])
    if session.status is not SessionStatus.active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="This session is already closed"
        )

    next_index = await db.scalar(
        select(func.coalesce(func.max(Turn.index), -1) + 1).where(Turn.session_id == session.id)
    )
    turn = Turn(
        session_id=session.id,
        index=next_index or 0,
        speaker=Speaker.candidate,
        content=payload.content,
    )
    db.add(turn)
    await db.flush()
    return turn


@router.post("/{session_id}/stream", dependencies=[Depends(stream_limit)])
async def stream_question(
    request: Request, session: OwnedSession, db: DbSession
) -> StreamingResponse:
    """Stream the interviewer's next question, token by token."""
    await _lock_session(db, session.id)
    await db.refresh(session, attribute_names=["status", "cost_usd", "turns"])
    if session.status is not SessionStatus.active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="This session is already closed"
        )

    # A call that has started may cross the limit, and the scorecard is still
    # available after it: this only stops new questions.
    if session.cost_usd >= settings.session_cost_ceiling_usd:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="This session has reached its spend guardrail. End it to see your scorecard.",
        )

    turns = list(session.turns)
    asked = sum(1 for t in turns if t.speaker == Speaker.interviewer)
    if asked >= MAX_QUESTIONS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This interview has run its course. End it to see your scorecard.",
        )
    if turns and turns[-1].speaker is Speaker.interviewer:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The last question is still waiting for your answer.",
        )

    provider = request.app.state.llm
    system = interviewer_system(MAX_QUESTIONS)
    messages = [
        {
            "role": "user",
            "content": interviewer_context(
                session.role_title, session.seniority, session.focus_areas
            ),
        },
        *_build_messages(turns),
    ]

    next_index = turns[-1].index + 1 if turns else 0
    session_id = session.id
    model = settings.llm_model_interviewer

    # What the tools can see is fixed here, before the model runs. None of them
    # takes an id, so nothing it writes can point one at another session.
    uses_tools = bool(getattr(provider, "supports_tools", False))
    search = None
    if uses_tools and await has_job_description(db, session_id):
        from app.db import SessionFactory

        search = make_search(SessionFactory, session_id)
    tool_ctx = ToolContext(
        focus_areas=list(session.focus_areas or []),
        transcript=[t.content for t in turns],
        questions_asked=asked,
        max_questions=MAX_QUESTIONS,
        search_job_description=search,
    )
    spent_before = session.cost_usd or 0.0

    async def generator() -> AsyncIterator[str]:
        from app.db import SessionFactory

        results: list[StreamResult] = []

        def used() -> Usage:
            """Every call so far, the one still running included."""
            return Usage(
                model=model,
                input_tokens=sum(r.usage.input_tokens for r in results),
                output_tokens=sum(r.usage.output_tokens for r in results),
            )

        visible: list[str] = []
        convo = list(messages)
        recorded = False
        try:
            yield _sse("start", {"index": next_index})

            rounds = MAX_TOOL_ROUNDS if uses_tools else 0
            for round_no in range(rounds + 1):
                # The last round offers no tools, so a model that keeps asking
                # for them still has to write the question. Nor does a session
                # that has reached its limit.
                offer = None
                if (
                    round_no < rounds
                    and spent_before + used().cost_usd < settings.session_cost_ceiling_usd
                ):
                    offer = tool_specs(tool_ctx)

                result = StreamResult()
                results.append(result)
                extra = {"tools": offer} if uses_tools else {}
                # If the reader leaves, Starlette cancels this generator at its
                # next await, and with it the request to the model.
                async for piece in provider.stream(
                    system=system, messages=convo, model=model, result=result, **extra
                ):
                    visible.append(piece)
                    yield _sse("token", {"text": piece})

                calls = result.tool_calls if offer else []
                if not calls:
                    break

                # Every tool_use needs a tool_result, so calls past the cap are
                # answered with an error instead of being dropped.
                assistant_blocks: list[dict] = []
                if result.text:
                    assistant_blocks.append({"type": "text", "text": result.text})
                tool_results: list[dict] = []
                for n, call in enumerate(calls):
                    assistant_blocks.append(
                        {
                            "type": "tool_use",
                            "id": call.id,
                            "name": call.name,
                            "input": call.input if call.input is not None else {},
                        }
                    )
                    if n < MAX_CALLS_PER_ROUND:
                        yield _sse("tool", {"name": call.name[:64]})
                        outcome = await run_tool(call.name, call.input, tool_ctx)
                    else:
                        outcome = ToolOutcome(
                            False, {"error": f"at most {MAX_CALLS_PER_ROUND} tool calls per turn"}
                        )
                    async with SessionFactory() as write, write.begin():
                        write.add(
                            ToolCall(
                                session_id=session_id,
                                turn_index=next_index,
                                round=round_no,
                                name=call.name[:64],
                                arguments=(
                                    call.input
                                    if call.input is not None
                                    else {"unparsed": call.raw[:2000]}
                                ),
                                result=outcome.result,
                                ok=outcome.ok,
                            )
                        )
                    tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": call.id,
                            "content": json.dumps(outcome.result, ensure_ascii=False),
                            "is_error": not outcome.ok,
                        }
                    )
                convo = [
                    *convo,
                    {"role": "assistant", "content": assistant_blocks},
                    {"role": "user", "content": tool_results},
                ]

            text = "".join(visible).strip()
            if not text:
                yield _sse("error", {"detail": "The interviewer produced no response."})
                return

            # Committed before `done` is sent, so in a transaction of its own:
            # the request's one is only over after the response.
            total = used()
            async with SessionFactory() as write, write.begin():
                write.add(
                    Turn(
                        session_id=session_id,
                        index=next_index,
                        speaker=Speaker.interviewer,
                        content=text,
                        input_tokens=total.input_tokens,
                        output_tokens=total.output_tokens,
                        cost_usd=total.cost_usd,
                    )
                )
                await write.execute(
                    update(InterviewSession)
                    .where(InterviewSession.id == session_id)
                    .values(cost_usd=InterviewSession.cost_usd + total.cost_usd)
                )
            recorded = True

            yield _sse(
                "done",
                {
                    "index": next_index,
                    "content": text,
                    "cost_usd": round(total.cost_usd, 6),
                },
            )
        except LLMError:
            # Only to the log: it names the provider and quotes what it said.
            logger.exception("stream failed")
            yield _sse(
                "error", {"detail": "The interviewer could not be reached. Try again in a moment."}
            )
        except Exception:
            logger.exception("unexpected stream failure")
            yield _sse("error", {"detail": "The interviewer is unavailable right now."})
        finally:
            # A question that failed, or that nobody stayed to read, was paid
            # for as well. Without this, leaving just before the end of every
            # question would be a way around the limit.
            cost = used().cost_usd
            if cost and not recorded:
                with anyio.CancelScope(shield=True):
                    await _add_cost(session_id, cost)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # Or nginx keeps it all and sends it in one piece at the end.
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{session_id}/complete", response_model=ScorecardOut)
async def complete_session(request: Request, session: OwnedSession, db: DbSession) -> Scorecard:
    await _lock_session(db, session.id)
    await db.refresh(session, attribute_names=["status", "scorecard", "turns"])
    if session.status is SessionStatus.completed and session.scorecard is not None:
        return session.scorecard

    turns = list(session.turns)
    if len([t for t in turns if t.speaker == Speaker.candidate]) == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Answer at least one question before ending the session.",
        )

    try:
        draft, usage = await score_transcript(request.app.state.llm, turns)
    except ScoringError as exc:
        logger.error("scoring failed for session %s: %s", session.id, exc)
        await _add_cost(session.id, exc.usage.cost_usd)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not produce a scorecard. Your transcript is saved -- try again.",
        ) from exc

    card = Scorecard(
        session_id=session.id,
        overall=draft.overall,
        summary=draft.summary,
        dimensions=[d.model_dump() for d in draft.dimensions],
        strengths=draft.strengths,
        gaps=draft.gaps,
    )
    db.add(card)
    session.status = SessionStatus.completed
    session.completed_at = datetime.now(UTC)
    session.cost_usd = InterviewSession.cost_usd + usage.cost_usd
    await db.flush()
    return card
