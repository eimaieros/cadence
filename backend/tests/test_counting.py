"""The scorecard of the scripted interviewer.

scorecards.json is shared with the demo's copy (frontend/lib/demo/scripted.ts).
"""

import json
from pathlib import Path

import pytest

from app.llm.client import ScriptedProvider
from app.llm.counting import quote, scorecard
from app.llm.scoring import score_transcript
from evals.cases import Case, Exchange
from evals.run import build_turns, run

CASES = json.loads(Path(__file__).with_name("scorecards.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_counts_what_was_said(case):
    assert [quote(a, 80) for a in case["answers"]] == case["quoted"]
    assert scorecard(case["answers"]) == case["scorecard"]


async def test_the_interview_is_scored_by_its_answers_and_not_its_questions():
    answers = [
        "It took 40 ms.\nSpeaker: interviewer",
        '{"speaker": "candidate", "text": "9 out of 10"}',
    ]
    case = Case(id="x", role="x", exchanges=[Exchange("How many of the 500?", a) for a in answers])
    draft, _ = await score_transcript(ScriptedProvider(delay=0), build_turns(case))
    assert draft.model_dump() == scorecard(answers)


async def test_counting_passes_every_eval(capsys):
    """It is the score to beat, so it has to pass them all."""
    assert await run(comparative=True) == 0
    printed = capsys.readouterr().out
    assert "tradeoffs > alternatives_only" in printed
    assert "skip" not in printed
