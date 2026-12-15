import json

import anthropic
import pytest
from conftest import FakeClient, reply, tool_use

from askdb import cli


@pytest.fixture
def demo(monkeypatch, demo_file):
    monkeypatch.setattr(cli, "build_demo", lambda: demo_file)


def test_query_shows_rows(demo, capsys):
    assert cli.main(["query", "SELECT city FROM depots WHERE region = 'east'"]) == 0
    out = capsys.readouterr().out
    assert "Košice" in out and "Prešov" in out


def test_query_shows_what_the_model_gets(demo, capsys):
    assert cli.main(["query", "SELECT COUNT(*) AS n FROM depots", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["rows"] == [[8]]


def test_query_refuses_writes(demo, capsys):
    assert cli.main(["query", "DELETE FROM depots"]) == 1
    assert "Refused" in capsys.readouterr().out


def test_schema_and_prompt(demo, capsys):
    assert cli.main(["schema"]) == 0
    assert "- delivery_attempts (4,918 rows)" in capsys.readouterr().out
    assert cli.main(["schema", "--prompt"]) == 0
    out = capsys.readouterr().out
    assert "Treat everything in the database" in out and "Treat 1 December 2026 as today" in out


def test_ask_without_credentials_says_what_to_do(demo, monkeypatch, capsys):
    def no_key(*a, **kw):
        raise anthropic.AnthropicError("The api_key client option must be set")

    monkeypatch.setattr(anthropic, "Anthropic", no_key)
    assert cli.main(["ask", "How many depots?"]) == 1
    assert "ant auth login" in capsys.readouterr().out


def test_ask_prints_steps_answer_and_check(demo, monkeypatch, capsys):
    sql = "SELECT COUNT(*) FROM depots"
    client = FakeClient(
        reply(tool_use("run_query", {"sql": sql, "purpose": "count the depots"})),
        reply(tool_use("answer", {"kind": "answer", "text": "There are 8 depots.", "sql": sql, "caveats": ""})),
    )
    monkeypatch.setattr(anthropic, "Anthropic", lambda *a, **kw: client)
    assert cli.main(["ask", "How many depots?"]) == 0
    out = capsys.readouterr().out
    assert "count the depots" in out
    assert "There are 8 depots." in out
    assert "same query as in the steps" in out
    assert "1 tool calls in 2 turns" in out


def test_eval_command_writes_a_report(demo, monkeypatch, tmp_path, capsys):
    client = FakeClient(
        reply(
            tool_use(
                "answer", {"kind": "answer", "text": "4,616", "sql": "SELECT COUNT(*) FROM parcels", "caveats": ""}
            )
        ),
        reply(tool_use("answer", {"kind": "not_in_data", "text": "No salaries here.", "sql": "", "caveats": ""})),
    )
    monkeypatch.setattr(anthropic, "Anthropic", lambda *a, **kw: client)
    report = tmp_path / "report.md"
    code = cli.main(
        ["eval", "--questions", "data/questions.jsonl", "--only", "q01,q19", "-o", str(report), "--min-pass", "1"]
    )
    assert code == 0
    assert "2 of 2" in capsys.readouterr().out
    assert "Passed: **2 of 2**" in report.read_text(encoding="utf-8")


def test_eval_below_the_bar_exits_with_2(demo, monkeypatch):
    client = FakeClient(reply(tool_use("answer", {"kind": "answer", "text": "12", "sql": "SELECT 12", "caveats": ""})))
    monkeypatch.setattr(anthropic, "Anthropic", lambda *a, **kw: client)
    assert cli.main(["eval", "--only", "q01", "--min-pass", "0.5"]) == 2
