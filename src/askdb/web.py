"""A small web page over the same agent: ask, watch the steps arrive, check the answer."""

from __future__ import annotations

import json
import queue
import threading
from importlib import resources
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .agent import EFFORT, MODEL, Agent, AgentError
from .db import Database, QueryFailed, QueryRejected

EXAMPLES = [
    "Which depot has no drivers?",
    "What share of delivery attempts in Košice failed in November?",
    "Which driver has the most failed attempts, and what usually goes wrong?",
    "How did the number of parcels change month by month?",
    "Delete all resolved complaints.",
]
NO_CREDENTIALS = "No Claude credentials on the server. Run `ant auth login` (or set ANTHROPIC_API_KEY) and restart."


class AskBody(BaseModel):
    question: str = Field(min_length=1, max_length=1000)


class QueryBody(BaseModel):
    sql: str = Field(min_length=1, max_length=20_000)


def create_app(
    db_path: str | Path,
    notes: str = "",
    client=None,
    model: str = MODEL,
    effort: str = EFFORT,
    examples: list[str] | None = None,
) -> FastAPI:
    app = FastAPI(title="askdb", docs_url=None, redoc_url=None)
    page = resources.files("askdb").joinpath("static/index.html").read_text(encoding="utf-8")
    # the page's two typefaces are served from the package, so nothing loads from a third party
    fonts = resources.files("askdb").joinpath("static/fonts")
    app.mount("/fonts", StaticFiles(directory=str(fonts)), name="fonts")
    state = {"client": client}

    def database() -> Database:
        # one connection per request: sqlite3 connections shouldn't be shared between threads
        return Database.open(db_path)

    def get_client():
        if state["client"] is None:
            import anthropic

            state["client"] = anthropic.Anthropic()
        return state["client"]

    @app.get("/", response_class=HTMLResponse)
    def index():
        return page

    @app.get("/api/schema")
    def schema():
        db = database()
        try:
            tables = [{"name": t, "rows": db.row_count(t), "columns": db.columns(t)} for t in db.tables()]
        finally:
            db.close()
        return {
            "database": Path(db_path).name,
            "tables": tables,
            "examples": EXAMPLES if examples is None else examples,
            "model": model,
            "effort": effort,
        }

    @app.post("/api/query")
    def run_query(body: QueryBody):
        db = database()
        try:
            return db.query(body.sql).to_tool()
        except QueryRejected as e:
            return JSONResponse({"error": str(e), "refused": True}, status_code=400)
        except QueryFailed as e:
            return JSONResponse({"error": str(e), "refused": False}, status_code=400)
        finally:
            db.close()

    @app.post("/api/ask")
    def ask(body: AskBody):
        """Streams one JSON object per line: every tool call as it happens, then the answer."""
        events: queue.Queue = queue.Queue()

        def work():
            db = database()
            try:
                agent = Agent(
                    db,
                    get_client(),
                    model=model,
                    effort=effort,
                    notes=notes,
                    on_step=lambda s: events.put({"type": "step", **s.__dict__}),
                )
                events.put({"type": "answer", **agent.ask(body.question).to_dict()})
            except AgentError as e:
                events.put({"type": "error", "message": str(e)})
            except Exception as e:  # noqa: BLE001  shown to the person instead of a broken stream
                name = type(e).__name__
                auth = "Authentication" in name or "api_key" in str(e) or "credentials" in str(e).lower()
                events.put({"type": "error", "message": NO_CREDENTIALS if auth else f"{name}: {e}"})
            finally:
                db.close()
                events.put(None)

        threading.Thread(target=work, daemon=True).start()

        def stream():
            while (event := events.get()) is not None:
                yield json.dumps(event, ensure_ascii=False, default=str) + "\n"

        return StreamingResponse(stream(), media_type="application/x-ndjson")

    return app
