import type { Scorecard } from "../schemas";

/* The scripted interviewer of the backend, for the demo: the questions of
   backend/app/llm/client.py and the scoring of backend/app/llm/counting.py. The
   tests read both and fail when the two stop saying the same. */

export const MAX_QUESTIONS = 6; // backend/app/routers/sessions.py
export const COST_CEILING_USD = 0.5; // settings.session_cost_ceiling_usd

export const QUESTION_BANK = [
  "Walk me through a system you've shipped that had real users on it. What was the hardest constraint you were working under?",
  "You mentioned that setup -- where would it break first if traffic went up ten times overnight, and how would you know?",
  "Tell me about a bug that took you far too long to find. What was the actual cause, and what did you change afterwards so it couldn't happen again?",
  "How do you decide when a piece of code is worth abstracting versus leaving duplicated? Give me a case where you got that call wrong.",
  "Describe a time you disagreed with someone on a technical decision. What did you do, and what happened?",
  "Last one: what's something in your current stack you think is a mistake, and what would you replace it with?",
];

export const CLOSING =
  "That's everything I wanted to cover. Thanks -- end the session to see your scorecard.";

export interface ScriptTurn {
  speaker: "interviewer" | "candidate";
  content: string;
}

/** An answer without a number is asked for one. Otherwise, the next in the bank:
    follow-ups count as questions too. */
export function nextQuestion(turns: ScriptTurn[]): string {
  const asked = turns.filter((t) => t.speaker === "interviewer").length;
  const last = turns[turns.length - 1];
  if (last && last.speaker === "candidate" && !hasNumber(last.content)) {
    return `Before we move on -- you said "${quote(last.content, 80)}". What number would you put on that: users, requests, latency or money?`;
  }
  return QUESTION_BANK[asked] ?? CLOSING;
}

/* ---- Scoring by counting ------------------------------------------------- */

const NUMBER =
  /(?:^|[^A-Za-z0-9])(?!(?:19[6-9]|20[1-3])[0-9](?![0-9.,]*[0-9]))[0-9]|\b(?:hundred|thousand|million|billion|percent|half|twice|doubled)\b/i;
const REASON =
  /\b(?:because|instead of|rather than|trade-?offs?|downside|otherwise|so that|the cost (?:of|is|was)|would have (?:cost|meant)|at the expense)\b/i;
const SENTENCE = /\S.*?(?:[.!?]+(?=\s|$)|$)/gs;
const WORD = /[A-Za-z][A-Za-z0-9.+#_-]*/g;

const NAMES = new Set(
  (
    "angular api aws azure cache cached caches caching celery css database databases deadlock deploy" +
    " deployed django docker endpoint endpoints fastapi flask gcp html index indexes java javascript" +
    " kafka kotlin kubernetes latency lock locked locks migration migrations mongodb mysql nginx pool" +
    " postgres python queries query queue queues redis replica replicas retries retry rollback schema" +
    " server servers sqlite svelte terraform thread threads throughput timeout timeouts transaction" +
    " transactions typescript vue webhook webhooks websocket websockets worker workers"
  ).split(" "),
);
const NAMES_AS_WRITTEN = new Set(["React", "Node", "Go", "Rust", "Swift", "Spring", "Express"]);
const NOT_NAMES = new Set(["OK", "EU", "UK", "US", "USA", "CEO", "CTO", "HR"]);

const SHORT = 25;
const LONG = 200;
const ENOUGH_WORDS = 25;

export const hasNumber = (text: string) => NUMBER.test(text);

const words = (text: string) => text.split(/\s+/).filter(Boolean);
const sentences = (text: string) => text.trim().match(SENTENCE) ?? [];

/** The first sentence, cut at a word if it is long. */
export function quote(text: string, limit = 90): string {
  const whole = words(sentences(text)[0] ?? "").join(" ");
  const sentence = [...(whole.replace(/[.!?]+$/, "") || whole)];
  if (sentence.length <= limit) return sentence.join("");
  const start = sentence.slice(0, limit + 1);
  const space = start.lastIndexOf(" ");
  return start.slice(0, space === -1 ? limit : Math.min(space, limit)).join("").replace(/[ ,;:-]+$/, "") + "…";
}

/** The technical things they name, each once, as first written. */
function namesIn(answers: string[]): string[] {
  const found = new Map<string, string>();
  for (const answer of answers) {
    const shouting = answer === answer.toUpperCase();
    for (const match of answer.match(WORD) ?? []) {
      const word = match.replace(/[.+_-]+$/, "");
      const capitals = word.match(/[A-Z]/g)?.length ?? 0;
      if (
        NAMES.has(word.toLowerCase()) ||
        NAMES_AS_WRITTEN.has(word) ||
        (capitals > 1 && !shouting && !NOT_NAMES.has(word)) ||
        /[0-9]/.test(word)
      ) {
        if (!found.has(word.toLowerCase())) found.set(word.toLowerCase(), word);
      }
    }
  }
  return [...found.values()];
}

const count = <T>(items: T[], test: (item: T) => boolean) => items.filter(test).length;
const share = (hits: number, total: number) => 1 + Math.floor((8 * hits + total) / (2 * total));
const inWords = (n: number) => (n === 1 ? "1 word" : `${n} words`);
const listed = (items: string[]) =>
  items.length === 1 ? items[0] : `${items.slice(0, -1).join(", ")} and ${items[items.length - 1]}`;

/** The first sentence that has it, or the part around it if that is long. */
function firstWith(pattern: RegExp, answers: string[]): string {
  const passages = [...answers.flatMap(sentences), ...answers];
  const passage = words(passages.find((p) => pattern.test(p)) ?? "").join(" ");
  const found = passage.match(pattern);
  if (!found) return quote(passage);
  // Counted in characters, as Python does: an emoji is one.
  const chars = [...passage];
  const before = [...passage.slice(0, found.index)].length;
  if (before + found[0].length <= 80) return quote(passage);
  return "…" + quote(chars.slice(chars.lastIndexOf(" ", before - 31) + 1).join(""));
}

export function scoreByCounting(answers: string[]): Omit<Scorecard, "created_at"> {
  const total = answers.length;
  const lengths = answers.map((a) => words(a).length);
  const allWords = lengths.reduce((a, b) => a + b, 0);
  const names = namesIn(answers);
  const numbers = answers.map(hasNumber);
  const reasons = answers.map((a) => REASON.test(a));
  const fitting = count(lengths, (n) => n >= SHORT && n <= LONG);
  const withNumber = count(numbers, Boolean);
  const withReason = count(reasons, Boolean);
  const perSentence = allWords / Math.max(1, answers.reduce((n, a) => n + sentences(a).length, 0));

  const named =
    names.length === 0
      ? "You named no technology."
      : names.length <= 4
        ? `You named ${listed(names)}.`
        : `You named ${names.length} technical things, ${listed(names.slice(0, 3))} among them.`;

  const enough = allWords >= ENOUGH_WORDS;
  const reads = enough ? 5 - count([20, 25, 30, 40], (n) => perSentence > n) : 1;

  const dimensions = [
    { name: "Technical depth", score: count([0, 1, 3, 6, 10], (n) => names.length >= n), note: named },
    {
      name: "Structure",
      score: share(fitting, total),
      note:
        total === 1
          ? `${inWords(lengths[0] ?? 0)}. Between ${SHORT} and ${LONG} is about right out loud.`
          : `${fitting} of ${total} answers had between ${SHORT} and ${LONG} words, about right out loud.`,
    },
    {
      name: "Specificity",
      score: share(withNumber, total),
      note:
        total === 1
          ? `The answer had ${withNumber ? "a" : "no"} number in it.`
          : `${withNumber} of ${total} answers had a number in them.`,
    },
    {
      name: "Trade-off reasoning",
      score: share(withReason, total),
      note:
        total === 1
          ? withReason
            ? "The answer said why."
            : "The answer didn't say why."
          : `${withReason} of ${total} answers said why.`,
    },
    {
      name: "Communication",
      score: reads,
      note: enough ? `${Math.floor(perSentence + 0.5)} words to a sentence, on average.` : "Too few words to tell.",
    },
  ];

  const strengths: string[] = [];
  if (withNumber) strengths.push(`You gave a number: "${firstWith(NUMBER, answers)}".`);
  if (withReason) strengths.push(`You said why: "${firstWith(REASON, answers)}".`);

  const gaps: string[] = [];
  const shortest = Math.min(...lengths);
  const longest = Math.max(...lengths);
  if (shortest < SHORT) {
    gaps.push(
      `One answer was only ${inWords(shortest)}: "${quote(answers[lengths.indexOf(shortest)] ?? "")}". ` +
        "Say what the problem was, what you did, and how it ended.",
    );
  }
  if (withNumber < total) {
    gaps.push(
      `No number in "${quote(answers[numbers.indexOf(false)] ?? "")}". How many users, requests, milliseconds or euros?`,
    );
  }
  if (withReason < total) {
    gaps.push(
      `After "${quote(answers[reasons.indexOf(false)] ?? "")}", say what you turned down and what it would have cost.`,
    );
  }
  if (longest > LONG) gaps.push(`One answer ran to ${longest} words. Start with how it ended.`);
  if (reads < 4 && enough) gaps.push("Shorter sentences are easier to follow out loud.");

  const scores = dimensions.map((d) => d.score);
  const best = Math.max(...scores);
  const worst = Math.min(...scores);
  return {
    overall: (scores.reduce((a, b) => a + b, 0) - 5) * 5, // all ones is 0, all fives is 100
    summary:
      "No model read this. The score comes from counting, so it can tell that you gave a number and not " +
      "whether it was a good one." +
      (best > worst
        ? ` Highest: ${dimensions[scores.indexOf(best)]?.name}. Lowest: ${dimensions[scores.indexOf(worst)]?.name}.`
        : ""),
    dimensions,
    strengths,
    gaps: gaps.length
      ? gaps.slice(0, 3)
      : ["Nothing that counting can find. Ask somebody who has done the job to read it."],
  };
}
