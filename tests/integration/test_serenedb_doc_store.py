"""Dedicated SereneDB database, independent of application PostgreSQL."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.utils.serenedb_conn import SereneDBConnection


def test_connection_lifecycle_and_recovery() -> None:
    assert os.environ["SERENEDB_DSN"]
    engine = SereneDBConnection()
    try:
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda n: engine._run("SELECT %s::int", (n,)), range(34)))
        assert results == [[(i,)] for i in range(34)]
        assert engine.health() == {"type": "serenedb", "status": "green"}
        with pytest.raises(RuntimeError, match="SereneDB operation failed") as exc:
            engine._run("SELECT missing_column_with_private_value")
        assert "private_value" not in str(exc.value)
        assert engine._run("SELECT 1") == [(1,)]
    finally:
        engine.close()
        engine.close()
    with pytest.raises(RuntimeError, match="closed"):
        engine.health()


def test_scoped_chunk_writes_and_rollback() -> None:
    from uuid import uuid4

    import psycopg

    store = SereneDBConnection()
    table = "multirag_" + uuid4().hex
    rows = [
        {"id": "a", "doc_id": "same", "chunk_data": {"city": "武汉"}, "tag_kwd": ["x", "y"], "extra": {"own": 1}, "extra2": False, "content_with_weight": "\\'"},
        {"id": "b", "doc_id": "same", "q_4_vec": [0.0, 3, 0, 0], "available_int": 0, "compile_kwd": "doc"},
    ]
    try:
        with psycopg.connect(os.environ["SERENEDB_DSN"], autocommit=True) as inspect:
            assert store.insert(rows, table, "k") == []
            assert store.insert(rows, table, "k") == []
            assert "kb_id" not in rows[0]
            assert store.index_exist(table, "k")
            with pytest.raises(ValueError):
                store.create_idx(table, "k", 8)
            assert store.get("a", table, ["other"]) is None
            assert store.get("b", table, ["k"]) is None
            got = store.get("b", table, ["k"], include_unavailable=True)
            assert got and got["q_4_vec"] == [0, 3, 0, 0] and "q_4_vec_n" not in got
            assert inspect.execute(f"SELECT q_4_vec_n,compile_kwd FROM {table} WHERE id='b'").fetchone() == ([0, 1, 0, 0], "doc")
            assert store.insert([{"id": "neighbor", "doc_id": "same"}], table, "other") == []
            for bad in ({"id": "neighbor"}, {"id": "invalid", "q_4_vec": [0]}, {"id": "invalid", "q_4_vec": [1, 0, float("nan"), 0]}, {"id": "invalid", "chunk_data": "bad"}):
                with pytest.raises(ValueError):
                    store.insert([{"id": "partial", "doc_id": "same"}, bad], table, "k")
            assert inspect.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (3,)
            assert store.update({"id": "b"}, {"available_int": 1, "q_4_vec": [3, 0, 0, 0]}, table, "k")
            assert inspect.execute(f"SELECT q_4_vec,q_4_vec_n FROM {table} WHERE id='b'").fetchone() == ([3, 0, 0, 0], [1, 0, 0, 0])
            assert store.update({"tag_kwd": "x"}, {"add": {"tag_kwd": "z"}}, table, "k")
            assert inspect.execute(f"SELECT tag_kwd FROM {table} WHERE id='a'").fetchone() == (["x", "y", "z"],)
            assert store.update({"id": "a"}, {"remove": {"tag_kwd": "x"}}, table, "k")
            row = store.get("a", table, ["k"])
            assert row and row["chunk_data"] == {"city": "武汉"} and row["tag_kwd"] == ["y", "z"] and row["own"] == 1 and row["extra2"] is False
            for invalid in ({}, {"id": []}, {"unknown": "foo"}, {"must_not": {"exists": "doc_id", "other": "x"}}):
                with pytest.raises(ValueError):
                    store.delete(invalid, table, "k")
            assert store.delete({"id": ["a", "neighbor"]}, table, "k") == 1
            store.delete_idx(table, "k")
            assert inspect.execute(f"SELECT id,kb_id FROM {table}").fetchall() == [("neighbor", "other")]
    finally:
        store._run(f"DROP TABLE IF EXISTS {table}", fetch=False)
        store.close()


def test_serenedb_recovers_partial_schema_and_rejects_unavailable_server(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    from uuid import uuid4

    import psycopg

    table = "multirag_" + uuid4().hex
    # Hold the loopback port without accepting connections. No unrelated
    # listener or credential should be involved in the failure.
    with socket.socket() as port, monkeypatch.context() as blocked:
        port.bind(("127.0.0.1", 0))
        blocked.setenv("SERENEDB_DSN", f"postgresql://fixture:never_log@127.0.0.1:{port.getsockname()[1]}/fixture")
        with pytest.raises(RuntimeError) as error:
            SereneDBConnection()
        assert "never_log" not in str(error.value)
    engine = SereneDBConnection()
    try:
        with psycopg.connect(os.environ["SERENEDB_TEST_DSN"], autocommit=True, prepare_threshold=None) as sql:
            with ThreadPoolExecutor(max_workers=4) as workers:
                assert all(workers.map(lambda i: engine.create_idx(table, f"kb{i}", 4), range(4)))
            assert engine.index_exist(table, "kb1")
            assert engine.insert([{"id": "one", "doc_id": "d", "q_4_vec": [2.0, 0, 0, 0]}], table, "kb1") == []
            sql.execute(f"DROP INDEX idx_{table}")
            assert not engine.index_exist(table, "kb1")
            assert engine.create_idx(table, "kb1", 0)
            assert engine.index_exist(table, "kb1")
            assert sql.execute(f"SELECT q_4_vec,q_4_vec_n FROM {table}").fetchone() == ([2.0, 0, 0, 0], [1.0, 0, 0, 0])
            with pytest.raises(ValueError):
                engine.create_idx(table, "kb2", 3)
            assert sql.execute(f"SELECT id FROM {table}").fetchall() == [("one",)]
    finally:
        engine._run(f"DROP TABLE IF EXISTS {table}", fetch=False)
        engine.close()
    with pytest.raises(RuntimeError, match="closed"):
        engine.index_exist(table, "kb1")
    with pytest.raises(RuntimeError, match="closed"):
        engine.delete_idx(table, "kb1")
