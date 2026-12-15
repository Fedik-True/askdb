"""The agent loop: Claude asks for tools, this code runs them against the read-only database, until it answers.

The loop is written out by hand instead of using the SDK's tool runner, because every step
is recorded for the person reading the answer, and the final answer is checked here
before anyone sees it: its SQL is run again and the rows are shown next to the text.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import resources

from .db import Database, QueryFailed, QueryRejected, QueryResult
from .tools import FINAL, TOOLS, run_tool

MODEL = os.environ.get("ASKDB_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("ASKDB_EFFORT", "medium")
MAX_TURNS = 12


class AgentError(RuntimeError):
    pass


@dataclass
class Step:
    tool: str
    input: dict
    output: str
    is_error: bool
    ms: float


@dataclass
class Answer:
    question: str
    kind: str  # answer, not_in_data, not_allowed, gave_up
    text: str
    sql: str = ""
    caveats: str = ""
    result: QueryResult | None = None  # the answer's SQL, run again by us
    check: str = ""  # what happened when we ran it again
    steps: list[Step] = field(default_factory=list)
    turns: int = 0
    usage: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "question": self.question,
            "kind": self.kind,
            "text": self.text,
            "sql": self.sql,
            "caveats": self.caveats,
            "check": self.check,
            "result": self.result.to_tool() if self.result else None,
            "steps": [s.__dict__ for s in self.steps],
            "turns": self.turns,
            "usage": self.usage,
        }


def system_prompt(db: Database, notes: str = "") -> str:
    instructions = resources.files("askdb").joinpath("prompts/system.md").read_text(encoding="utf-8")
    parts = [instructions.strip(), "Tables:\n" + db.overview()]
    if notes:
        parts.append("About this data: " + notes)
    return "\n\n".join(parts)


class Agent:
    def __init__(
        self,
        db: Database,
        client=None,
        model: str = MODEL,
        effort: str = EFFORT,
        notes: str = "",
        max_turns: int = MAX_TURNS,
        on_step: Callable[[Step], None] | None = None,
    ):
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self.db = db
        self.client = client
        self.model = model
        self.effort = effort
        self.max_turns = max_turns
        self.on_step = on_step
        # the tools and system prompt are the same for every question, so they get their own cache breakpoint
        self.system = [{"type": "text", "text": system_prompt(db, notes), "cache_control": {"type": "ephemeral"}}]

    def ask(self, question: str) -> Answer:
        messages: list[dict] = [{"role": "user", "content": question}]
        steps: list[Step] = []
        usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}

        for turn in range(1, self.max_turns + 1):
            response = self.client.beta.messages.create(
                model=self.model,
                max_tokens=8000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                system=self.system,
                tools=TOOLS,
                # the conversation grows by one round per turn: cache it, so each turn pays only for what's new
                cache_control={"type": "ephemeral"},
                output_config={"effort": self.effort},
                messages=messages,
            )
            for key in usage:
                usage[key] += getattr(response.usage, key, 0) or 0

            if response.stop_reason == "refusal":
                raise AgentError("Claude declined to answer this question.")
            if response.stop_reason == "max_tokens":
                raise AgentError("Claude's reply was cut off (max_tokens).")

            # the whole assistant turn goes back unchanged, thinking blocks included
            messages.append({"role": "assistant", "content": response.content})
            calls = [b for b in response.content if b.type == "tool_use"]

            if not calls:
                # it answered in plain text instead of calling the answer tool
                text = "\n".join(b.text for b in response.content if b.type == "text").strip()
                return self._finish(
                    question, {"kind": "answer", "text": text, "sql": "", "caveats": ""}, steps, turn, usage
                )

            final = next((c for c in calls if c.name == FINAL), None)
            if final is not None:
                return self._finish(question, dict(final.input), steps, turn, usage)

            results = []
            for call in calls:
                started = time.perf_counter()
                output, is_error = run_tool(self.db, call.name, dict(call.input))
                step = Step(call.name, dict(call.input), output, is_error, (time.perf_counter() - started) * 1000)
                steps.append(step)
                if self.on_step:
                    self.on_step(step)
                results.append({"type": "tool_result", "tool_use_id": call.id, "content": output, "is_error": is_error})
            messages.append({"role": "user", "content": results})

        return Answer(
            question,
            "gave_up",
            f"No answer after {self.max_turns} rounds of queries. The question may need to be more specific.",
            steps=steps,
            turns=self.max_turns,
            usage=usage,
        )

    def _finish(self, question: str, data: dict, steps: list[Step], turns: int, usage: dict) -> Answer:
        answer = Answer(
            question=question,
            kind=data.get("kind", "answer"),
            text=data.get("text", "").strip(),
            sql=(data.get("sql") or "").strip(),
            caveats=(data.get("caveats") or "").strip(),
            steps=steps,
            turns=turns,
            usage=usage,
        )
        if answer.sql:
            # don't take the model's word for it: run its SQL and show what it really returns
            try:
                answer.result = self.db.query(answer.sql)
                ran = [s for s in steps if s.tool == "run_query" and not s.is_error]
                same = any(_same_sql(s.input.get("sql", ""), answer.sql) for s in ran)
                answer.check = "ran again, same query as in the steps" if same else "ran again, not among the steps"
            except (QueryRejected, QueryFailed) as e:
                answer.check = f"the answer's SQL doesn't run: {e}"
        elif answer.kind == "answer":
            answer.check = "no SQL given, so the answer can't be checked"
        return answer


def _same_sql(a: str, b: str) -> bool:
    norm = lambda s: " ".join(s.replace(";", " ").split()).lower()  # noqa: E731
    return norm(a) == norm(b)


def dumps(answer: Answer) -> str:
    return json.dumps(answer.to_dict(), ensure_ascii=False, indent=2, default=str)
