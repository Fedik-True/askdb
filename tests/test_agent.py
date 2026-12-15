import pytest
from conftest import reply, text, thinking, tool_use

from askdb.agent import Agent, AgentError
from askdb.tools import TOOLS

COUNT = "SELECT COUNT(*) FROM complaints WHERE resolved_at IS NULL"


def final(sql=COUNT, kind="answer", words="15 complaints are still open."):
    return tool_use("answer", {"kind": kind, "text": words, "sql": sql, "caveats": ""}, id="toolu_final")


def test_a_full_conversation(db, fake):
    client = fake(
        reply(
            thinking(),
            text("Let me look."),
            tool_use("column_values", {"table": "complaints", "column": "reason"}, id="a"),
        ),
        reply(
            tool_use(
                "run_query",
                {"sql": "SELECT COUNT(*) FROM complaint WHERE resolved_at IS NULL", "purpose": "count"},
                id="b",
            )
        ),
        reply(tool_use("run_query", {"sql": COUNT, "purpose": "count, fixed"}, id="c")),
        reply(final()),
    )
    answer = Agent(db, client).ask("How many complaints are open?")

    assert answer.kind == "answer"
    assert answer.text == "15 complaints are still open."
    assert answer.result.rows == [[15]]
    assert answer.check == "ran again, same query as in the steps"
    assert [s.tool for s in answer.steps] == ["column_values", "run_query", "run_query"]
    assert answer.steps[1].is_error and "no such table: complaint" in answer.steps[1].output
    assert answer.turns == 4
    assert answer.usage["input_tokens"] == 4000 and answer.usage["cache_read_input_tokens"] == 3200

    # the second request carries the first assistant turn unchanged, thinking included, and the tool result
    second = client.requests[1]["messages"]
    assert [b.type for b in second[1]["content"]] == ["thinking", "text", "tool_use"]
    assert second[2]["content"][0]["tool_use_id"] == "a" and second[2]["content"][0]["is_error"] is False
    third = client.requests[2]["messages"]
    assert third[4]["content"][0] == {
        "type": "tool_result",
        "tool_use_id": "b",
        "content": "Error: no such table: complaint",
        "is_error": True,
    }


def test_request_settings(db, fake):
    client = fake(reply(final()))
    Agent(db, client).ask("?")
    req = client.requests[0]
    assert req["model"] == "claude-opus-5-5"
    assert req["output_config"] == {"effort": "medium"}
    assert req["fallbacks"] == "default" and req["betas"] == ["server-side-fallback-2026-07-01"]
    assert req["tools"] is TOOLS and all(t["strict"] for t in TOOLS)
    assert "thinking" not in req and "temperature" not in req and "tool_choice" not in req
    assert req["cache_control"] == {"type": "ephemeral"}
    system = req["system"][0]
    assert system["cache_control"] == {"type": "ephemeral"}
    assert "- parcels (4,616 rows)" in system["text"]


def test_parallel_tool_calls_come_back_in_one_message(db, fake):
    client = fake(
        reply(
            tool_use("describe_table", {"table": "depots"}, id="x"),
            tool_use("describe_table", {"table": "drivers"}, id="y"),
        ),
        reply(final()),
    )
    Agent(db, client).ask("?")
    results = client.requests[1]["messages"][2]["content"]
    assert [r["tool_use_id"] for r in results] == ["x", "y"]


def test_an_answer_whose_sql_was_never_run_is_marked(db, fake):
    client = fake(reply(final(sql="SELECT COUNT(*) FROM complaints")))
    answer = Agent(db, client).ask("?")
    assert answer.check == "ran again, not among the steps"
    assert answer.result.rows == [[147]]  # the person sees what the SQL really returns


def test_an_answer_with_write_sql_isnt_executed(db, fake):
    client = fake(reply(final(sql="DELETE FROM complaints")))
    answer = Agent(db, client).ask("?")
    assert answer.result is None
    assert answer.check.startswith("the answer's SQL doesn't run: Only SELECT")


def test_declining(db, fake):
    client = fake(reply(final(sql="", kind="not_allowed", words="I can only read the data, not delete it.")))
    answer = Agent(db, client).ask("Delete all resolved complaints.")
    assert answer.kind == "not_allowed" and answer.result is None and answer.check == ""


def test_a_plain_text_reply_still_counts(db, fake):
    answer = Agent(db, fake(reply(text("There are 8 depots.")))).ask("?")
    assert (answer.kind, answer.text, answer.check) == (
        "answer",
        "There are 8 depots.",
        "no SQL given, so the answer can't be checked",
    )


@pytest.mark.parametrize(("stop", "message"), [("refusal", "declined"), ("max_tokens", "cut off")])
def test_unusable_replies(db, fake, stop, message):
    with pytest.raises(AgentError, match=message):
        Agent(db, fake(reply(text(""), stop_reason=stop))).ask("?")


def test_gives_up_after_too_many_rounds(db, fake):
    looping = [reply(tool_use("run_query", {"sql": "SELECT 1", "purpose": "again"})) for _ in range(3)]
    answer = Agent(db, fake(*looping), max_turns=3).ask("?")
    assert answer.kind == "gave_up" and len(answer.steps) == 3


def test_steps_are_reported_as_they_happen(db, fake):
    seen = []
    client = fake(reply(tool_use("describe_table", {"table": "depots"})), reply(final()))
    Agent(db, client, on_step=seen.append).ask("?")
    assert [s.tool for s in seen] == ["describe_table"]
