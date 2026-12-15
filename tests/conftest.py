from types import SimpleNamespace

import pytest

from askdb.db import Database, build_demo


@pytest.fixture(scope="session")
def demo_file(tmp_path_factory):
    return build_demo(tmp_path_factory.mktemp("db") / "courier.db")


@pytest.fixture
def db(demo_file):
    database = Database.open(demo_file, time_limit=1.0)
    yield database
    database.close()


# ---------------------------------------------------------------- a scripted stand-in for the Claude API


def tool_use(name, input, id=None):
    return SimpleNamespace(type="tool_use", name=name, input=input, id=id or f"toolu_{name}_{len(str(input))}")


def text(t):
    return SimpleNamespace(type="text", text=t)


def thinking():
    return SimpleNamespace(type="thinking", thinking="", signature="sig")


def reply(*content, stop_reason=None):
    if stop_reason is None:
        stop_reason = "tool_use" if any(c.type == "tool_use" for c in content) else "end_turn"
    usage = SimpleNamespace(
        input_tokens=1000, output_tokens=50, cache_read_input_tokens=800, cache_creation_input_tokens=0
    )
    return SimpleNamespace(content=list(content), stop_reason=stop_reason, usage=usage)


class FakeClient:
    """Plays back prepared replies and keeps every request, so tests can look at what would have been sent."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        # keep a snapshot: the agent goes on appending to the same list
        self.requests.append({**kwargs, "messages": [dict(m) for m in kwargs["messages"]]})
        if not self.replies:
            raise AssertionError("the agent asked for more replies than the test prepared")
        return self.replies.pop(0)


@pytest.fixture
def fake():
    return FakeClient
