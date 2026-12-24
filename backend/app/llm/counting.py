"""A scorecard without a model: it counts.

Answers with a number in them, answers that say why, what they name, how long
they are. The scripted interviewer scores with this, and the evals use it as the
score to beat: a model that can't do better than counting isn't worth paying for.

Counting can't tell whether an answer is true or any good, and the summary says
so. frontend/lib/demo/scripted.ts does the same in TypeScript. Both are held to
tests/scorecards.json.
"""

from __future__ import annotations

import re

# "p95" and "S3" are names, and "2026" on its own is a year.
_NUMBER = re.compile(
    r"(?:^|[^A-Za-z0-9])(?!(?:19[6-9]|20[1-3])[0-9](?![0-9.,]*[0-9]))[0-9]"
    r"|\b(?:hundred|thousand|million|billion|percent|half|twice|doubled)\b",
    re.I,
)
_REASON = re.compile(
    r"\b(?:because|instead of|rather than|trade-?offs?|downside|otherwise|so that"
    r"|the cost (?:of|is|was)|would have (?:cost|meant)|at the expense)\b",
    re.I,
)
_SENTENCE = re.compile(r"\S.*?(?:[.!?]+(?=\s|$)|$)", re.S)
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9.+#_-]*")

_NAMES = frozenset(
    "angular api aws azure cache cached caches caching celery css database databases deadlock deploy"
    " deployed django docker endpoint endpoints fastapi flask gcp html index indexes java javascript"
    " kafka kotlin kubernetes latency lock locked locks migration migrations mongodb mysql nginx pool"
    " postgres python queries query queue queues redis replica replicas retries retry rollback schema"
    " server servers sqlite svelte terraform thread threads throughput timeout timeouts transaction"
    " transactions typescript vue webhook webhooks websocket websockets worker workers".split()
)
# Words of every day, unless they are written like the product.
_NAMES_AS_WRITTEN = frozenset({"React", "Node", "Go", "Rust", "Swift", "Spring", "Express"})
_NOT_NAMES = frozenset({"OK", "EU", "UK", "US", "USA", "CEO", "CTO", "HR"})

SHORT, LONG = 25, 200  # words, for an answer said out loud
ENOUGH_WORDS = 25  # under this, there is nothing to say about how it reads


def has_number(text: str) -> bool:
    return bool(_NUMBER.search(text))


def quote(text: str, limit: int = 90) -> str:
    """The first sentence, cut at a word if it is long."""
    sentence = _sentences(text)[0] if text.strip() else ""
    sentence = " ".join(sentence.split())
    sentence = sentence.rstrip(".!?") or sentence
    if len(sentence) <= limit:
        return sentence
    return sentence[: limit + 1].rsplit(" ", 1)[0][:limit].rstrip(" ,;:-") + "…"


def _sentences(text: str) -> list[str]:
    return _SENTENCE.findall(text.strip())


def _names(answers: list[str]) -> list[str]:
    """The technical things they name, each once, as first written."""
    found: dict[str, str] = {}
    for answer in answers:
        shouting = answer == answer.upper()
        for word in _WORD.findall(answer):
            word = word.rstrip(".+_-")
            capitals = len(re.findall("[A-Z]", word))
            if (
                word.lower() in _NAMES
                or word in _NAMES_AS_WRITTEN
                or (capitals > 1 and not shouting and word not in _NOT_NAMES)
                or re.search("[0-9]", word)
            ):
                found.setdefault(word.lower(), word)
    return list(found.values())


def _share(hits: int, total: int) -> int:
    """1 for none of them, 5 for all, rounded to the nearest."""
    return 1 + (8 * hits + total) // (2 * total)


def _listed(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def scorecard(answers: list[str]) -> dict:
    total = len(answers)
    lengths = [len(a.split()) for a in answers]
    words = sum(lengths)
    names = _names(answers)
    numbers = [has_number(a) for a in answers]
    reasons = [bool(_REASON.search(a)) for a in answers]
    fitting = [SHORT <= n <= LONG for n in lengths]
    per_sentence = words / max(1, sum(len(_sentences(a)) for a in answers))

    depth = sum(len(names) >= n for n in (0, 1, 3, 6, 10))
    if not names:
        named = "You named no technology."
    elif len(names) <= 4:
        named = f"You named {_listed(names)}."
    else:
        named = f"You named {len(names)} technical things, {_listed(names[:3])} among them."

    if words < ENOUGH_WORDS:
        reads, how = 1, "Too few words to tell."
    else:
        reads = 5 - sum(per_sentence > n for n in (20, 25, 30, 40))
        how = f"{int(per_sentence + 0.5)} words to a sentence, on average."

    if total == 1:
        length = f"{_words(lengths[0])}. Between {SHORT} and {LONG} is about right out loud."
        number = (
            "The answer had a number in it." if numbers[0] else "The answer had no number in it."
        )
        reason = "The answer said why." if reasons[0] else "The answer didn't say why."
    else:
        length = f"{sum(fitting)} of {total} answers had between {SHORT} and {LONG} words, about right out loud."
        number = f"{sum(numbers)} of {total} answers had a number in them."
        reason = f"{sum(reasons)} of {total} answers said why."

    dimensions = [
        {"name": "Technical depth", "score": depth, "note": named},
        {"name": "Structure", "score": _share(sum(fitting), total), "note": length},
        {"name": "Specificity", "score": _share(sum(numbers), total), "note": number},
        {"name": "Trade-off reasoning", "score": _share(sum(reasons), total), "note": reason},
        {"name": "Communication", "score": reads, "note": how},
    ]

    strengths = []
    if any(numbers):
        strengths.append(f'You gave a number: "{_first_with(_NUMBER, answers)}".')
    if any(reasons):
        strengths.append(f'You said why: "{_first_with(_REASON, answers)}".')

    gaps = []
    if min(lengths) < SHORT:
        shortest = min(lengths)
        gaps.append(
            f'One answer was only {_words(shortest)}: "{quote(answers[lengths.index(shortest)])}". '
            "Say what the problem was, what you did, and how it ended."
        )
    if not all(numbers):
        first = quote(answers[numbers.index(False)])
        gaps.append(f'No number in "{first}". How many users, requests, milliseconds or euros?')
    if not all(reasons):
        first = quote(answers[reasons.index(False)])
        gaps.append(f'After "{first}", say what you turned down and what it would have cost.')
    if max(lengths) > LONG:
        gaps.append(f"One answer ran to {max(lengths)} words. Start with how it ended.")
    if reads < 4 and words >= ENOUGH_WORDS:
        gaps.append("Shorter sentences are easier to follow out loud.")

    scores = [d["score"] for d in dimensions]
    best = dimensions[scores.index(max(scores))]["name"]
    worst = dimensions[scores.index(min(scores))]["name"]
    return {
        "overall": (sum(scores) - 5) * 5,  # all ones is 0, all fives is 100
        "summary": (
            "No model read this. The score comes from counting, so it can tell that you gave a number "
            "and not whether it was a good one."
            + (f" Highest: {best}. Lowest: {worst}." if max(scores) > min(scores) else "")
        ),
        "dimensions": dimensions,
        "strengths": strengths,
        "gaps": gaps[:3]
        or ["Nothing that counting can find. Ask somebody who has done the job to read it."],
    }


def _words(n: int) -> str:
    return "1 word" if n == 1 else f"{n} words"


def _first_with(pattern: re.Pattern[str], answers: list[str]) -> str:
    """The first sentence that has it, or the part around it if that is long."""
    passages = [s for a in answers for s in _sentences(a)] + answers
    passage = " ".join(next(p for p in passages if pattern.search(p)).split())
    found = pattern.search(passage)
    if not found or found.end() <= 80:
        return quote(passage)
    start = passage.rfind(" ", 0, found.start() - 30) + 1
    return "…" + quote(passage[start:])
