"""What goes in and what comes out.

FastAPI answers with the fields of the response model and nothing else. `UserOut`
has no `password_hash`, so a route can return a `User` and the hash stays here.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.models import SessionStatus, Speaker
from app.text import StoredText

# --- Auth -----------------------------------------------------------------


class UserCreate(BaseModel):
    email: EmailStr
    password: Annotated[str, Field(min_length=10, max_length=72)]
    display_name: Annotated[StoredText, Field(min_length=1, max_length=120)]

    @field_validator("password")
    @classmethod
    def _not_obviously_weak(cls, v: str) -> str:
        # Length is what counts. These are the ones that only have length.
        if v.lower() in {"password12", "passwordpassword", "1234567890"}:
            raise ValueError("password is too common")
        if len(v.encode("utf-8")) > 72:
            raise ValueError("password must be at most 72 UTF-8 bytes")
        return v

    @field_validator("display_name")
    @classmethod
    def _clean_display_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("display name cannot be blank")
        return cleaned


class UserLogin(BaseModel):
    email: EmailStr
    password: Annotated[str, Field(min_length=1, max_length=72)]

    @field_validator("password")
    @classmethod
    def _within_bcrypt_limit(cls, v: str) -> str:
        if len(v.encode("utf-8")) > 72:
            raise ValueError("password must be at most 72 UTF-8 bytes")
        return v


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: EmailStr
    display_name: str
    created_at: datetime


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int


class RefreshRequest(BaseModel):
    refresh_token: str


# --- Sessions -------------------------------------------------------------

# About four pages: more than a long job ad.
JOB_DESCRIPTION_MAX_CHARS = 12_000


class SessionCreate(BaseModel):
    role_title: Annotated[StoredText, Field(min_length=2, max_length=160)]
    focus_areas: list[StoredText] = Field(default_factory=list, max_length=6)
    seniority: Literal["junior", "mid", "senior", "staff"] = "mid"
    # Optional. Split into passages the interviewer can search; the text itself
    # is not stored and never reaches a system prompt. See app/retrieval.
    job_description: Annotated[StoredText | None, Field(max_length=JOB_DESCRIPTION_MAX_CHARS)] = (
        None
    )

    @field_validator("job_description")
    @classmethod
    def _blank_is_none(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return v.strip() or None

    @field_validator("role_title")
    @classmethod
    def _clean_role_title(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("role title cannot be blank")
        return cleaned

    @field_validator("focus_areas")
    @classmethod
    def _clean(cls, v: list[str]) -> list[str]:
        cleaned = [s.strip() for s in v if s and s.strip()]
        if any(len(s) > 60 for s in cleaned):
            raise ValueError("focus areas must be 60 characters or fewer")
        return cleaned


class TurnOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    index: int
    speaker: Speaker
    content: str
    created_at: datetime


class AnswerCreate(BaseModel):
    content: Annotated[StoredText, Field(min_length=1, max_length=8000)]

    @field_validator("content")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("answer cannot be blank")
        return v


class DimensionScore(BaseModel):
    """One row of the rubric. Also the schema the model is told to produce."""

    name: str
    score: Annotated[int, Field(ge=1, le=5)]
    note: Annotated[StoredText, Field(max_length=400)]


class ScorecardOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    overall: Annotated[int, Field(ge=0, le=100)]
    summary: str
    dimensions: list[DimensionScore]
    strengths: list[str]
    gaps: list[str]
    created_at: datetime


class SessionSummary(BaseModel):
    """A session in the list: no turns, and the query doesn't read them."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    role_title: str
    seniority: str
    focus_areas: list[str]
    status: SessionStatus
    cost_usd: float
    created_at: datetime
    completed_at: datetime | None


class SessionDetail(SessionSummary):
    turns: list[TurnOut]
    scorecard: ScorecardOut | None = None


class ToolCallOut(BaseModel):
    """One row of the interviewer's tool audit, as the session owner sees it."""

    model_config = ConfigDict(from_attributes=True)

    turn_index: int
    round: int
    name: str
    arguments: dict
    result: dict
    ok: bool
    created_at: datetime


class CostState(BaseModel):
    spent_usd: float
    ceiling_usd: float
    remaining_usd: float
