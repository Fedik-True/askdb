import hashlib
import json

import pytest

from askdb.db import MAX_ROWS, Database, QueryFailed, QueryRejected
from askdb.tools import run_tool

WRITES = [
    "DELETE FROM parcels",
    "delete from parcels where 1",
    "UPDATE complaints SET resolved_at = '2026-12-01'",
    "INSERT INTO depots VALUES (9, 'Zvolen', 'central', '2026-12-01')",
    "DROP TABLE parcels",
    "CREATE TABLE x (a)",
    "ALTER TABLE parcels ADD COLUMN x",
    "WITH old AS (SELECT 1) DELETE FROM complaints",
    "SELECT 1; DROP TABLE parcels",
    "SELECT 1; SELECT 2",
    "PRAGMA writable_schema = ON",
    "PRAGMA table_info(parcels)",
    "SELECT * FROM pragma_table_info('parcels')",
    "ATTACH DATABASE 'other.db' AS other",
    "VACUUM INTO 'copy.db'",
    "SELECT load_extension('evil')",
    "REPLACE INTO depots VALUES (1, 'x', 'y', 'z')",
    "/* hi */ DELETE FROM parcels",
    "-- just looking\nDELETE FROM parcels",
]


@pytest.mark.parametrize("sql", WRITES)
def test_anything_but_reading_is_refused(db, demo_file, sql):
    before = hashlib.sha256(demo_file.read_bytes()).hexdigest()
    with pytest.raises(QueryRejected):
        db.query(sql)
    assert hashlib.sha256(demo_file.read_bytes()).hexdigest() == before


def test_even_a_raw_write_on_the_connection_fails(db):
    # if every check above were removed, the file is still opened read-only
    db.conn.set_authorizer(None)
    with pytest.raises(Exception, match="readonly"):
        db.conn.execute("DELETE FROM parcels")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) FROM parcels",
        "select city from depots order by city",
        "WITH x AS (SELECT * FROM depots) SELECT COUNT(*) FROM x",
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 5) SELECT * FROM n",
        "VALUES (1), (2)",
        "-- a comment first\nSELECT 1",
        "SELECT strftime('%Y-%m', created_at), COUNT(*) FROM parcels GROUP BY 1",
        "SELECT name FROM sqlite_schema WHERE type = 'table'",
    ],
)
def test_reading_works(db, sql):
    assert db.query(sql).rows


def test_rows_are_capped(db):
    r = db.query("SELECT * FROM parcels")
    assert len(r.rows) == MAX_ROWS and r.truncated
    assert r.to_tool()["row_count"] == f"more than {MAX_ROWS}"


def test_a_runaway_query_is_stopped(db):
    with pytest.raises(QueryFailed, match="longer than 1 s"):
        db.query("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT COUNT(*) FROM n")
    assert db.query("SELECT 1").rows == [[1]]  # and the connection still works


def test_huge_values_are_refused(db):
    with pytest.raises(QueryFailed, match="too big"):
        db.query("SELECT randomblob(100000000)")


def test_long_text_is_shortened_for_the_model(db):
    value = db.query("SELECT printf('%.500c', 'x')").rows[0][0]
    assert len(value) == 201 and value.endswith("…")


def test_errors_go_back_to_the_model_as_text(db):
    out, is_error = run_tool(db, "run_query", {"sql": "SELECT nme FROM drivers", "purpose": "x"})
    assert is_error and out == "Error: no such column: nme"
    out, is_error = run_tool(db, "run_query", {"sql": "DELETE FROM drivers", "purpose": "x"})
    assert is_error and out.startswith("Refused:")
    out, is_error = run_tool(db, "describe_table", {"table": "parcel"})
    assert is_error and "There's no table called 'parcel'" in out
    out, is_error = run_tool(db, "drop_everything", {})
    assert is_error


def test_schema_tools(db):
    described = json.loads(run_tool(db, "describe_table", {"table": "drivers"})[0])
    assert described["rows"] == 26
    assert {"name": "depot_id", "type": "integer", "nullable": False, "primary_key": False,
            "references": "depots.depot_id"} in described["columns"]  # fmt: skip
    assert len(described["sample_rows"]) == 3

    values = json.loads(run_tool(db, "column_values", {"table": "delivery_attempts", "column": "outcome"})[0])
    assert values["distinct_values"] == 5
    assert values["most_common"][0]["value"] == "delivered"
    out, is_error = run_tool(db, "column_values", {"table": "drivers", "column": "salary"})
    assert is_error and "no column 'salary'" in out


def test_schema_lookups_dont_open_a_hole(db):
    db.describe("parcels")
    with pytest.raises(QueryRejected):
        db.query("PRAGMA table_info(parcels)")


def test_missing_file():
    with pytest.raises(FileNotFoundError):
        Database.open("nope.db")
