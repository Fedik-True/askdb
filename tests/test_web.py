import json

import pytest
from conftest import FakeClient, reply, text, tool_use
from fastapi.testclient import TestClient

from askdb.web import create_app

SQL = "SELECT d.city FROM depots d LEFT JOIN drivers r ON r.depot_id = d.depot_id WHERE r.driver_id IS NULL"


@pytest.fixture
def make(demo_file):
    def make(*replies, client=None):
        return TestClient(create_app(demo_file, client=client or FakeClient(*replies)))

    return make


def events(response):
    return [json.loads(line) for line in response.text.splitlines()]


def test_page_and_schema(make):
    web = make()
    assert "<title>askdb</title>" in web.get("/").text
    info = web.get("/api/schema").json()
    assert info["database"] == "courier.db"
    assert [t["name"] for t in info["tables"]][:2] == ["depots", "drivers"]
    assert info["model"] == "claude-opus-5-5" and info["examples"]


def test_query_console_uses_the_same_guard(make):
    web = make()
    ok = web.post("/api/query", json={"sql": "SELECT COUNT(*) FROM depots"})
    assert ok.status_code == 200 and ok.json()["rows"] == [[8]]
    refused = web.post("/api/query", json={"sql": "DELETE FROM complaints"})
    assert refused.status_code == 400 and refused.json()["refused"] is True
    failed = web.post("/api/query", json={"sql": "SELECT nme FROM drivers"})
    assert failed.status_code == 400 and failed.json() == {"error": "no such column: nme", "refused": False}


def test_ask_streams_steps_then_the_answer(make):
    web = make(
        reply(tool_use("run_query", {"sql": SQL, "purpose": "depots without drivers"})),
        reply(tool_use("answer", {"kind": "answer", "text": "Trenčín has no drivers yet.", "sql": SQL, "caveats": ""})),
    )
    response = web.post("/api/ask", json={"question": "Which depot has no drivers?"})
    assert response.headers["content-type"].startswith("application/x-ndjson")
    step, answer = events(response)
    assert step["type"] == "step" and step["input"]["purpose"] == "depots without drivers"
    assert answer["type"] == "answer" and answer["result"]["rows"] == [["Trenčín"]]
    assert answer["check"] == "ran again, same query as in the steps"


def test_ask_reports_agent_errors(make):
    response = make(reply(text(""), stop_reason="refusal")).post("/api/ask", json={"question": "?"})
    assert events(response) == [{"type": "error", "message": "Claude declined to answer this question."}]


def test_ask_without_credentials(make):
    class NoKey:
        @property
        def beta(self):
            raise RuntimeError("Could not resolve authentication method. Expected credentials to be set")

    response = make(client=NoKey()).post("/api/ask", json={"question": "?"})
    assert "ant auth login" in events(response)[0]["message"]


def test_empty_question_is_rejected(make):
    assert make().post("/api/ask", json={"question": ""}).status_code == 422
