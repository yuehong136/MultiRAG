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
