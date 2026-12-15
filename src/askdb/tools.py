"""What the model can do: look at tables, look at values, run a SELECT, and hand in its answer."""

from __future__ import annotations

import json

from .db import Database, QueryFailed, QueryRejected

TOOLS = [
    {
        "name": "describe_table",
        "description": "Columns, types, foreign keys, row count and three sample rows of one table. "
        "Use it before querying a table you haven't looked at.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"table": {"type": "string", "description": "Exact table name."}},
            "required": ["table"],
            "additionalProperties": False,
        },
    },
    {
        "name": "column_values",
        "description": "The most common values of one column with their counts, plus how many distinct values and "
        "NULLs there are. Use it before filtering on a text column, so the filter matches how the data is "
        "actually written ('delivered' vs 'Delivered', 'Košice' vs 'Kosice').",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"table": {"type": "string"}, "column": {"type": "string"}},
            "required": ["table", "column"],
            "additionalProperties": False,
        },
    },
    {
        "name": "run_query",
        "description": "Run one read-only SQLite SELECT (or WITH ... SELECT) and get up to 50 rows back. Anything that "
        "writes, changes the schema, uses PRAGMA or ATTACH is refused, and queries are stopped after 3 seconds. "
        "Aggregate in SQL instead of fetching raw rows.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "sql": {"type": "string", "description": "A single SQLite SELECT statement."},
                "purpose": {"type": "string", "description": "One short sentence: what this query checks."},
            },
            "required": ["sql", "purpose"],
            "additionalProperties": False,
        },
    },
    {
        "name": "answer",
        "description": "Hand in the final answer. Call it exactly once, at the end, instead of replying with plain "
        "text.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["answer", "not_in_data", "not_allowed"],
                    "description": "answer: the data answers the question. not_in_data: it can't be answered from "
                    "this database. not_allowed: the user asked to change data or for something else you may not do.",
                },
                "text": {
                    "type": "string",
                    "description": "The answer in plain language and in the language of the question, with the "
                    "numbers from the query results. Two or three sentences.",
                },
                "sql": {
                    "type": "string",
                    "description": "The one SELECT whose result the answer is based on, exactly as run. Empty string "
                    "when kind is not 'answer'.",
                },
                "caveats": {
                    "type": "string",
                    "description": "Assumptions you made (how you read an ambiguous word, which dates count). "
                    "Empty string if none.",
                },
            },
            "required": ["kind", "text", "sql", "caveats"],
            "additionalProperties": False,
        },
    },
]

FINAL = "answer"


def run_tool(db: Database, name: str, args: dict) -> tuple[str, bool]:
    """Returns (content for the tool_result, is_error). Errors go back to the model so it can fix its query."""
    try:
        if name == "describe_table":
            data = db.describe(args["table"])
        elif name == "column_values":
            data = db.column_values(args["table"], args["column"])
        elif name == "run_query":
            data = db.query(args["sql"]).to_tool()
        else:
            return f"There's no tool called {name!r}.", True
    except QueryRejected as e:
        return f"Refused: {e}", True
    except QueryFailed as e:
        return f"Error: {e}", True
    except KeyError as e:
        return f"Missing argument {e}.", True
    return json.dumps(data, ensure_ascii=False, default=str), False
