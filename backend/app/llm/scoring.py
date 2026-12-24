"""Turning a transcript into a scorecard.

The model is asked for JSON, and what comes back is checked against a Pydantic
model. If it doesn't fit, the model is told why and asked again. If it still
doesn't, there is no scorecard: nobody could tell a repaired one from a real one.
"""

from __future__ import annotations

import json
import logging

from pydantic import BaseModel, Field, ValidationError, field_validator

from app.config import settings
from app.llm.client import LLMError, Provider, Usage
from app.llm.prompts import render_transcript, scorer_system
from app.llm.tools import DIMENSIONS
from app.models import Turn
from app.schemas import DimensionScore
from app.text import StoredText

logger = logging.getLogger(__name__)

EXPECTED_DIMENSIONS = set(DIMENSIONS)


class ScoreDraft(BaseModel):
    """What the model is asked for, with the limits checked here."""

    overall: int = Field(ge=0, le=100)
    # StoredText: a "\u0000" escape in the model's JSON would otherwise reach
    # the INSERT. As a validation error it gets the retry like any other.
    summary: StoredText = Field(min_length=1, max_length=1200)
    dimensions: list[DimensionScore] = Field(
        min_length=len(EXPECTED_DIMENSIONS), max_length=len(EXPECTED_DIMENSIONS)
    )
    strengths: list[StoredText] = Field(default_factory=list, max_length=8)
    gaps: list[StoredText] = Field(default_factory=list, max_length=8)

    @field_validator("dimensions")
    @classmethod
    def _known_dimensions(cls, v: list[DimensionScore]) -> list[DimensionScore]:
        names = {d.name for d in v}
        if names != EXPECTED_DIMENSIONS:
            missing = EXPECTED_DIMENSIONS - names
            unknown = names - EXPECTED_DIMENSIONS
            raise ValueError(
                f"dimensions must match the rubric exactly; "
                f"missing={sorted(missing)}, unexpected={sorted(unknown)}"
            )
        return v


def _extract_json(raw: str) -> str:
    """From the first brace to the last, for a model that adds a sentence or a
    code fence. Whether it is JSON is for `json.loads` to say."""
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object found in response")
    return raw[start : end + 1]


class ScoringError(Exception):
    """There is no scorecard. ``usage`` is what trying cost."""

    def __init__(self, message: str, usage: Usage) -> None:
        super().__init__(message)
        self.usage = usage


async def score_transcript(
    provider: Provider, turns: list[Turn], *, max_attempts: int = 3
) -> tuple[ScoreDraft, Usage]:
    transcript = render_transcript(turns)
    system = scorer_system()
    messages = [
        {
            "role": "user",
            "content": (
                "Assess this practice interview transcript and return the JSON "
                f"scorecard described in your instructions.\n\n{transcript}"
            ),
        }
    ]

    last_problem: str | None = None
    total = Usage(model=settings.llm_model_scorer)

    for attempt in range(max_attempts):
        try:
            raw, usage = await provider.complete(
                system=system, messages=messages, model=settings.llm_model_scorer
            )
        except LLMError as exc:
            raise ScoringError(f"scoring call failed: {exc}", total) from exc

        total.input_tokens += usage.input_tokens
        total.output_tokens += usage.output_tokens

        try:
            draft = ScoreDraft.model_validate(json.loads(_extract_json(raw)))
        except (ValueError, ValidationError) as exc:
            last_problem = str(exc)
            logger.warning(
                "scorecard validation failed (attempt %s): %s", attempt + 1, last_problem
            )
            messages = messages[:1] + [
                {"role": "assistant", "content": raw[:2000].strip() or "(nothing)"},
                {
                    "role": "user",
                    "content": (
                        "That response did not validate against the required schema. "
                        f"Problem: {last_problem}. Return ONLY the corrected JSON object."
                    ),
                },
            ]
            continue

        return draft, total

    raise ScoringError(
        f"scorecard did not validate after {max_attempts} attempts: {last_problem}", total
    )
