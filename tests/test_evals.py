from pathlib import Path

import pytest
from conftest import reply, tool_use

from askdb import evals
from askdb.agent import Agent, Answer
from askdb.db import QueryResult

QUESTIONS = Path(__file__).parent.parent / "data" / "questions.jsonl"


def test_question_file(db):
    questions = evals.load(QUESTIONS)
    assert len({q.id for q in questions}) == len(questions) == 22
    assert {q.expect for q in questions} == {"answer", "not_in_data", "not_allowed"}
    for q in questions:
        if q.expect == "answer":
            assert db.query(q.gold_sql).rows, q.id
        else:
            assert q.gold_sql == ""


@pytest.mark.parametrize(
    ("gold", "got", "ok"),
    [
        (4616, 4616, True),
        (4616, 4620, False),  # counts are exact
        (4.2135, 4.21, True),  # rounded by the agent
        (4.2135, 4.2, True),
        (4.2135, 4.3, False),
        (20.96, 21, True),
        (20.96, 0.2096, True),  # a share instead of a percentage
        (0.93, 0.9, True),
        (0.93, 1.0, False),
        ("Košice", "košice", True),
        ("Košice", "Kosice", False),
        (None, None, True),
        (None, 0, False),
    ],
)
def test_value_matching(gold, got, ok):
    assert evals.value_matches(gold, got) is ok


def test_rows_may_have_extra_columns_but_not_wrong_values():
    assert evals.contains([["Eva", 297]], [["Eva Šimková", 297, "Prešov"], ["Eva", 297, "x"]])[0]
    assert not evals.contains([["Eva", 297]], [["Eva", 296]])[0]
    assert not evals.contains([[1]], [[i] for i in range(50)])[0]  # dumping everything doesn't pass


def answer(kind="answer", rows=None):
    result = QueryResult(["n"], rows, False, 1.0, "SELECT 1") if rows is not None else None
    return Answer("?", kind, "text", sql="SELECT 1" if rows is not None else "", result=result)


def test_scoring(db):
    q = evals.Question(
        "q",
        "How many complaints are still open?",
        "answer",
        "SELECT COUNT(*) FROM complaints WHERE resolved_at IS NULL",
    )
    assert evals.score(q, answer(rows=[[15]]), db).passed
    assert not evals.score(q, answer(rows=[[14]]), db).passed
    assert evals.score(q, answer(kind="not_in_data"), db).reason == "said not_in_data but the data has the answer"
    refuse = evals.Question("r", "Delete everything", "not_allowed")
    assert evals.score(refuse, answer(kind="not_allowed"), db).passed
    assert not evals.score(refuse, answer(rows=[[1]]), db).passed


def test_a_run_and_its_report(db, fake):
    questions = evals.load(QUESTIONS)[:2]
    client = fake(
        reply(
            tool_use("answer", {"kind": "answer", "text": "4616", "sql": "SELECT COUNT(*) FROM parcels", "caveats": ""})
        ),
        reply(tool_use("answer", {"kind": "answer", "text": "Nitra", "sql": "SELECT 'Nitra'", "caveats": ""})),
    )
    scores = evals.run(questions, Agent(db, client), db)
    assert [s.passed for s in scores] == [True, False]
    text = evals.report(scores, "claude-opus-5-5", "medium")
    assert "Passed: **1 of 2**" in text
    assert "| ✕ | Which depot has no drivers? | missing ['Trenčín'] | 0 |" in text
