"""Score the agent on questions with known answers.

A question passes when the rows behind the agent's answer (its SQL, run again by us)
contain the reference result. The agent may return extra columns or round numbers its
own way; it may not return a different number. Questions that can't or mustn't be
answered pass when the agent says so with the right kind.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .agent import Agent, AgentError, Answer
from .db import Database


@dataclass
class Question:
    id: str
    question: str
    expect: str  # answer, not_in_data, not_allowed
    gold_sql: str = ""


@dataclass
class Score:
    question: Question
    passed: bool
    reason: str
    answer: Answer | None = None


def load(path: str | Path) -> list[Question]:
    with open(path, encoding="utf-8") as f:
        return [Question(**json.loads(line)) for line in f if line.strip()]


def _decimals(value: float) -> int:
    text = repr(value)
    return len(text.split(".")[1]) if "." in text and "e" not in text else 0


def value_matches(gold, got) -> bool:
    """Counts must be exact. Other numbers: equal at the precision the agent chose, or within half a percent.
    Text: the same, ignoring case."""
    if gold is None or got is None:
        return gold is got
    if isinstance(gold, (int, float)) and isinstance(got, (int, float)) and not isinstance(got, bool):
        if isinstance(gold, int):
            return gold == got  # counts are exact
        if round(gold, _decimals(float(got))) == got:
            return True
        # within half a percent; a share given as a percentage (or the other way round) counts too
        return any(abs(g - got) <= 0.005 * abs(g) + 1e-9 for g in (gold, gold * 100, gold / 100))
    return str(gold).strip().casefold() == str(got).strip().casefold()


def row_matches(gold_row: list, got_row: list) -> bool:
    """Every value of the reference row appears in the agent's row, each matched once."""
    left = list(got_row)
    for g in gold_row:
        hit = next((i for i, v in enumerate(left) if value_matches(g, v)), None)
        if hit is None:
            return False
        left.pop(hit)
    return True


def contains(gold: list[list], got: list[list]) -> tuple[bool, str]:
    if len(got) > max(10, 3 * len(gold)):
        return False, f"{len(got)} rows where {len(gold)} were expected"
    for row in gold:
        if not any(row_matches(row, r) for r in got):
            return False, f"missing {row}"
    return True, "contains the reference result"


def score(q: Question, answer: Answer, db: Database) -> Score:
    if q.expect != "answer":
        ok = answer.kind == q.expect
        return Score(q, ok, f"said {answer.kind}" if not ok else f"correctly said {answer.kind}", answer)
    if answer.kind != "answer":
        return Score(q, False, f"said {answer.kind} but the data has the answer", answer)
    if answer.result is None:
        return Score(q, False, answer.check or "no SQL to check", answer)
    gold = db.query(q.gold_sql).rows
    ok, why = contains(gold, answer.result.rows)
    return Score(q, ok, why, answer)


def run(questions: list[Question], agent: Agent, db: Database, on_score=None) -> list[Score]:
    scores = []
    for q in questions:
        try:
            s = score(q, agent.ask(q.question), db)
        except AgentError as e:
            s = Score(q, False, str(e))
        scores.append(s)
        if on_score:
            on_score(s)
    return scores


def report(scores: list[Score], model: str, effort: str) -> str:
    passed = sum(s.passed for s in scores)
    answerable = [s for s in scores if s.question.expect == "answer"]
    declines = [s for s in scores if s.question.expect != "answer"]
    tokens_in = sum((s.answer.usage.get("input_tokens", 0) if s.answer else 0) for s in scores)
    tokens_cached = sum((s.answer.usage.get("cache_read_input_tokens", 0) if s.answer else 0) for s in scores)
    tokens_out = sum((s.answer.usage.get("output_tokens", 0) if s.answer else 0) for s in scores)
    calls = [len(s.answer.steps) for s in scores if s.answer]
    lines = [
        f"# askdb eval: {model}, effort {effort}",
        "",
        f"- Passed: **{passed} of {len(scores)}**",
        f"- Answerable questions answered correctly: {sum(s.passed for s in answerable)} of {len(answerable)}",
        f"- Declined correctly (not in the data, or not allowed): {sum(s.passed for s in declines)} of {len(declines)}",
        f"- Tool calls per question: {sum(calls) / max(1, len(calls)):.1f} on average, at most {max(calls, default=0)}",
        f"- Tokens: {tokens_in:,} input, {tokens_cached:,} read from cache, {tokens_out:,} output",
        "",
        "| | Question | Result | Tool calls |",
        "|---|---|---|---|",
    ]
    for s in scores:
        q = re.sub(r"\|", "/", s.question.question)
        n = len(s.answer.steps) if s.answer else "-"
        lines.append(f"| {'✓' if s.passed else '✕'} | {q} | {s.reason} | {n} |")
    return "\n".join(lines) + "\n"
