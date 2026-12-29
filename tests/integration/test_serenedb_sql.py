"""The query scope is bound to real SereneDB rows, including aggregates."""

import os
from uuid import uuid4

import psycopg
import pytest

from core.utils.serenedb_conn import SereneDBConnection
from core.utils.serenedb_sql import run_sql


def test_serenedb_authorized_table_answers() -> None:
    assert os.environ["SERENEDB_DSN"]
    table = "multirag_" + uuid4().hex
    store = SereneDBConnection()
    try:
        store._run(f"CREATE TABLE {table} (id VARCHAR PRIMARY KEY, kb_id VARCHAR, doc_id VARCHAR, docnm_kwd VARCHAR, chunk_data JSON, available_int INTEGER, removed_kwd VARCHAR)", fetch=False)
        try:
            with store._connection() as writer:
                for row in [
                    ("a", "first", "d1", '{"cost":5}', 1, "N"),
                    ("b", "first", "d2", '{"cost":2}', 1, "N"),
                    ("c", "second", "d3", '{"cost":8}', 1, "N"),
                    ("d", "first", "d4", '{"cost":7}', 0, "N"),
                    ("e", "first", "d5", '{"cost":4}', 1, "Y"),
                ]:
                    writer.execute(f"INSERT INTO {table} VALUES (%s,%s,%s,'same name',%s,%s,%s)", row)
            with store._connection() as conn:
                total = f"SELECT SUM(CAST(json_extract_string(chunk_data, 'cost') AS INTEGER)) AS total FROM {table}"
                result = run_sql(conn, total, table, ["first"], 100, "json")
                assert result == {"columns": [{"name": "total"}], "rows": [[7]]}
                assert run_sql(conn, total + " WHERE doc_id != 'd1'", table, ["first", "second"], 100, "json")["rows"] == [[10]]
                select = f"SELECT doc_id FROM {table} WHERE kb_id='second' OR docnm_kwd LIKE '%name' ORDER BY doc_id LIMIT 200"
                assert run_sql(conn, select, table, ["first"], 1, "json")["rows"] == [["d1"]]
                assert run_sql(conn, select, table, ["first"], 128, "json")["rows"] == [["d1"], ["d2"]]
                assert run_sql(conn, select, table, ["third"], 128, "json")["rows"] == []
                assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
                with pytest.raises(psycopg.Error):
                    run_sql(conn, f"SELECT missing FROM {table}", table, ["first"], 10, "json")
                assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
                conn.execute("BEGIN")
                try:
                    with pytest.raises(RuntimeError, match="idle"):
                        run_sql(conn, select, table, ["first"], 5, "json")
                    assert conn.info.transaction_status == psycopg.pq.TransactionStatus.INTRANS
                finally:
                    conn.rollback()
            assert store._run(f"SELECT COUNT(*) FROM {table}") == [(5,)]
        finally:
            store._run(f"DROP TABLE {table}", fetch=False)
        assert store._run("SELECT table_name FROM information_schema.tables WHERE table_name = %s", (table,)) == []
    finally:
        store.close()
