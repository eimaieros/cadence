import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

import type { Scorecard } from "../schemas";
import { COST_CEILING_USD, MAX_QUESTIONS, QUESTION_BANK, nextQuestion, quote, scoreByCounting } from "./scripted";

/* The demo has its own copy of the scripted interviewer. These read the Python
   one and fail when the two say different things. */

const backend = (rel: string) => readFileSync(new URL(`../../../backend/app/${rel}`, import.meta.url), "utf8");
const client = backend("llm/client.py");

/** The Python literals inside `[ ... ]` after `name =`, adjacent strings joined. */
function pythonStrings(block: string): string[] {
  const joined = block.replace(/"\s*\n\s*"/g, ""); // "a " "b" across lines -> one literal
  return [...joined.matchAll(/"((?:[^"\\]|\\.)*)"/g)].map((m) => (m[1] ?? "").replace(/\\'/g, "'"));
}

function between(src: string, start: string, end: string): string {
  const i = src.indexOf(start);
  expect(i, `${start} not found`).toBeGreaterThanOrEqual(0);
  const j = src.indexOf(end, i + start.length);
  return src.slice(i + start.length, j);
}

describe("the demo's scripted interviewer matches the backend", () => {
  it("asks the same questions in the same order", () => {
    expect(QUESTION_BANK).toEqual(pythonStrings(between(client, "_QUESTION_BANK = [", "\n]")));
  });

  it("words the follow-up the same way", () => {
    const first = client.match(/f'(Before we move on[^']*)'/)?.[1] ?? "";
    const second = client.match(/f"(that: users[^"]*)"/)?.[1] ?? "";
    const answer = "I kept the site up through the whole festival. There was no outage at all.";
    const topic = "I kept the site up through the whole festival";
    expect(nextQuestion([{ speaker: "interviewer", content: QUESTION_BANK[0] ?? "" }, { speaker: "candidate", content: answer }])).toBe(
      first.replace("{topic}", topic) + second,
    );
  });

  it("uses the backend's question limit and spend ceiling", () => {
    expect(Number(backend("routers/sessions.py").match(/^MAX_QUESTIONS = (\d+)/m)![1])).toBe(MAX_QUESTIONS);
    expect(Number(backend("config.py").match(/session_cost_ceiling_usd: float = Field\(default=([\d.]+)/)![1])).toBe(
      COST_CEILING_USD,
    );
  });
});

interface Case {
  name: string;
  answers: string[];
  quoted: string[];
  scorecard: Omit<Scorecard, "created_at">;
}
const cases = JSON.parse(
  readFileSync(new URL("../../../backend/tests/scorecards.json", import.meta.url), "utf8"),
) as Case[];

describe("the demo scores like the backend", () => {
  it.each(cases)("$name", ({ answers, quoted, scorecard }) => {
    expect(answers.map((a) => quote(a, 80))).toEqual(quoted);
    expect(scoreByCounting(answers)).toEqual(scorecard);
  });
});
