"""ORM models.

* Rows that belong to a person are only reached through a query that filters on
  the signed-in user (`app/deps.py`).
* Primary keys are UUIDs. That is not access control, which is checked
  separately, but there is no next id to try.
* `cost_usd` is kept per turn and per session, and new interview calls stop at
  the configured limit.
* A session's turns and scorecard are `lazy="raise"`: whoever needs them asks
  for them, and forgetting to is an error instead of a hidden query.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import UserDefinedType

from app.db import Base


def _uuid() -> uuid.UUID:
    return uuid.uuid4()


class Vector(UserDefinedType):
    """pgvector's ``vector`` column, in its text form: ``[0.1,0.2]``.

    asyncpg has no codec for the type, and this is less than a dependency. No fixed
    dimension either: only an index would need one.
    """

    cache_ok = True

    def get_col_spec(self, **_kw) -> str:
        return "vector"

    def bind_processor(self, dialect):
        def process(value):
            if value is None:
                return None
            return "[" + ",".join(repr(float(v)) for v in value) + "]"

        return process

    def result_processor(self, dialect, coltype):
        def process(value):
            if value is None:
                return None
            body = value.strip()[1:-1]
            return [float(v) for v in body.split(",")] if body else []

        return process


class SessionStatus(enum.StrEnum):
    active = "active"
    completed = "completed"
    abandoned = "abandoned"


class Speaker(enum.StrEnum):
    interviewer = "interviewer"
    candidate = "candidate"


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True, nullable=False)
    # Never leaves the API: no response model has this field.
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class RefreshToken(Base):
    """One refresh token: its random id, never the token.

    Signing in starts a family. Each refresh uses up one row and adds the next. One
    that is used twice revokes the family.
    """

    __tablename__ = "refresh_tokens"

    token_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    family_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_refresh_tokens_user", "user_id"),
        Index("ix_refresh_tokens_family", "family_id"),
    )


class InterviewSession(Base):
    __tablename__ = "interview_sessions"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    role_title: Mapped[str] = mapped_column(String(160), nullable=False)
    focus_areas: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    seniority: Mapped[str] = mapped_column(String(40), default="mid", nullable=False)
    status: Mapped[SessionStatus] = mapped_column(
        Enum(SessionStatus, name="session_status"), default=SessionStatus.active, nullable=False
    )
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # passive_deletes: the database deletes them with their session (ON DELETE
    # CASCADE), so a delete doesn't have to load them first.
    turns: Mapped[list[Turn]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        order_by="Turn.index",
        lazy="raise",
        passive_deletes=True,
    )
    scorecard: Mapped[Scorecard | None] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        uselist=False,
        lazy="raise",
        passive_deletes=True,
    )

    __table_args__ = (
        # The composite order matters: every listing query filters by user_id
        # first and sorts by created_at, so user_id has to be the leading column.
        Index("ix_sessions_user_created", "user_id", "created_at"),
        CheckConstraint("cost_usd >= 0", name="ck_sessions_cost_non_negative"),
    )


class Turn(Base):
    __tablename__ = "turns"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    session_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("interview_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    index: Mapped[int] = mapped_column(Integer, nullable=False)
    speaker: Mapped[Speaker] = mapped_column(Enum(Speaker, name="speaker"), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    session: Mapped[InterviewSession] = relationship(back_populates="turns", lazy="raise")

    __table_args__ = (Index("ix_turns_session_index", "session_id", "index", unique=True),)


class Scorecard(Base):
    __tablename__ = "scorecards"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    session_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("interview_sessions.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )
    overall: Mapped[int] = mapped_column(Integer, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    # JSONB: it can be searched, and a new dimension isn't a migration.
    dimensions: Mapped[list[dict]] = mapped_column(JSONB, default=list, nullable=False)
    strengths: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    gaps: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    session: Mapped[InterviewSession] = relationship(back_populates="scorecard", lazy="raise")

    __table_args__ = (
        CheckConstraint("overall >= 0 AND overall <= 100", name="ck_scorecard_overall_range"),
    )


class ToolCall(Base):
    """One tool call of the interviewer: what it asked for and what it got back.

    Written as it happens, in a transaction of its own, so a stream that dies
    halfway still leaves a record. Goes with its session (ON DELETE CASCADE).
    """

    __tablename__ = "tool_calls"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    session_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("interview_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    # The interviewer turn being produced when the call ran, and which round of
    # tool use inside it.
    turn_index: Mapped[int] = mapped_column(Integer, nullable=False)
    round: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    arguments: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    result: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_tool_calls_session_turn", "session_id", "turn_index"),)


class JobDescriptionChunk(Base):
    """One passage of the job description pasted in with a session.

    The text is only kept as passages. Every search filters on ``session_id``, which
    comes from the server and not from the model. Goes with its session.
    """

    __tablename__ = "job_description_chunks"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    session_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("interview_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float]] = mapped_column(Vector(), nullable=False)

    __table_args__ = (
        UniqueConstraint("session_id", "ordinal", name="uq_job_description_chunks_session_ordinal"),
    )
