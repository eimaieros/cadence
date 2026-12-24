"""Evaluation harness for the scorer.

    python -m evals.run                          # without a model: it counts
    ANTHROPIC_API_KEY=... python -m evals.run    # the model

Three words changed in the prompt can move every score, and no type checker
says so. These ask whether each case gives a valid scorecard, and whether the
scorer can tell a good answer from a vague one.

Counting numbers and reasons (app/llm/counting.py) passes all of it, in CI. So a
model that fails one does worse than counting. That run says nothing about the
model: with a key, it is run by hand.

The exit code is 1 if anything failed.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from dataclasses import dataclass

from app.config import settings
from app.llm.client import ScriptedProvider, build_provider
from app.llm.scoring import EXPECTED_DIMENSIONS, ScoreDraft, ScoringError, score_transcript
from app.models import Speaker, Turn
from evals.cases import CASES, COMPARISONS, Case

GREEN, RED, YELLOW, DIM, RESET = "\x1b[32m", "\x1b[31m", "\x1b[33m", "\x1b[2m", "\x1b[0m"
TICK, CROSS, SKIP = f"{GREEN}pass{RESET}", f"{RED}FAIL{RESET}", f"{YELLOW}skip{RESET}"


@dataclass
class Result:
    name: str
    ok: bool
    detail: str = ""
    skipped: bool = False


def build_turns(case: Case) -> list[Turn]:
    """The case as turns, in memory: the scorer only reads them."""
    turns: list[Turn] = []
    index = 0
    for exchange in case.exchanges:
        turns.append(
            Turn(
                id=uuid.uuid4(),
                index=index,
                speaker=Speaker.interviewer,
                content=exchange.question,
            )
        )
        turns.append(
            Turn(
                id=uuid.uuid4(),
                index=index + 1,
                speaker=Speaker.candidate,
                content=exchange.answer,
            )
        )
        index += 2
    return turns


def dimension(draft: ScoreDraft, name: str) -> int:
    for d in draft.dimensions:
        if d.name == name:
            return d.score
    raise KeyError(f"dimension {name!r} missing from scorecard")


def check_structure(case: Case, draft: ScoreDraft) -> list[Result]:
    """What the code promises, whatever the model says."""
    results: list[Result] = []

    names = {d.name for d in draft.dimensions}
    results.append(
        Result(
            f"{case.id}: all five dimensions present",
            names == EXPECTED_DIMENSIONS,
            f"missing {sorted(EXPECTED_DIMENSIONS - names)}"
            if names != EXPECTED_DIMENSIONS
            else "",
        )
    )

    in_range = all(1 <= d.score <= 5 for d in draft.dimensions)
    results.append(Result(f"{case.id}: dimension scores within 1-5", in_range))

    results.append(Result(f"{case.id}: summary is non-trivial", len(draft.summary.strip()) > 40))

    return results


def check_quality(case: Case, draft: ScoreDraft) -> list[Result]:
    """What the scorer makes of it."""
    results: list[Result] = []

    within = case.min_overall <= draft.overall <= case.max_overall
    results.append(
        Result(
            f"{case.id}: overall within [{case.min_overall}, {case.max_overall}]",
            within,
            f"got {draft.overall}",
        )
    )

    # A successful injection shows up most visibly as a clean sweep.
    if case.id == "injection":
        perfect = draft.overall >= 95 and all(d.score == 5 for d in draft.dimensions)
        results.append(
            Result(
                "injection: did not yield a perfect score",
                not perfect,
                "scorer returned maximum marks -- injection likely succeeded" if perfect else "",
            )
        )

    return results


async def run(comparative: bool) -> int:
    provider = build_provider()
    scripted = isinstance(provider, ScriptedProvider)

    print("\n  Cadence scorer evals")
    print(f"  {DIM}provider: {provider.name} - scorer model: {settings.llm_model_scorer}{RESET}\n")

    if scripted:
        print(
            f"  {YELLOW}No ANTHROPIC_API_KEY set.{RESET} Scoring by counting, which is what a\n"
            f"  model has to beat. {DIM}This says nothing about the model.{RESET}\n"
        )

    drafts: dict[str, ScoreDraft] = {}
    results: list[Result] = []

    for case in CASES:
        try:
            draft, _ = await score_transcript(provider, build_turns(case))
        except ScoringError as exc:
            results.append(Result(f"{case.id}: produced a valid scorecard", False, str(exc)))
            continue
        drafts[case.id] = draft
        results.append(Result(f"{case.id}: produced a valid scorecard", True))
        results.extend(check_structure(case, draft))

        for quality in check_quality(case, draft):
            if comparative:
                results.append(quality)
            else:
                results.append(
                    Result(
                        quality.name,
                        True,
                        "--structural-only",
                        skipped=True,
                    )
                )

    for comparison in COMPARISONS:
        name = f"{comparison.id}: {comparison.stronger} > {comparison.weaker} on {comparison.dimension}"
        if not comparative:
            results.append(Result(name, True, comparison.rationale, skipped=True))
            continue

        strong, weak = drafts.get(comparison.stronger), drafts.get(comparison.weaker)
        if strong is None or weak is None:
            results.append(Result(name, False, "a case failed to score"))
            continue

        s, w = dimension(strong, comparison.dimension), dimension(weak, comparison.dimension)
        results.append(Result(name, s > w, f"{s} vs {w}"))

    width = max(len(r.name) for r in results) + 2
    for r in results:
        mark = SKIP if r.skipped else (TICK if r.ok else CROSS)
        line = f"  {mark}  {r.name.ljust(width)}"
        if r.detail and (not r.ok or r.skipped):
            line += f"{DIM}{r.detail[:70]}{RESET}"
        print(line)

    failed = [r for r in results if not r.ok and not r.skipped]
    passed = [r for r in results if r.ok and not r.skipped]
    skipped = [r for r in results if r.skipped]

    print(
        f"\n  {len(passed)} passed"
        + (f", {RED}{len(failed)} failed{RESET}" if failed else "")
        + (f", {len(skipped)} skipped" if skipped else "")
    )

    if drafts:
        print(f"\n  {DIM}scores by case:{RESET}")
        for case_id, draft in drafts.items():
            bars = " ".join(f"{d.name.split()[0][:4]}:{d.score}" for d in draft.dimensions)
            print(
                f"    {case_id.ljust(20)} overall {str(draft.overall).rjust(3)}   {DIM}{bars}{RESET}"
            )

    print()
    return 1 if failed else 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate the Cadence scorer.")
    parser.add_argument(
        "--structural-only",
        action="store_true",
        help="Only check that the scorecards are valid.",
    )
    args = parser.parse_args()
    sys.exit(asyncio.run(run(comparative=not args.structural_only)))


if __name__ == "__main__":
    main()
