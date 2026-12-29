from typing import Any
from unittest.mock import MagicMock

import psycopg
import pytest

from core.utils.serenedb_sql import run_sql


@pytest.mark.parametrize(
    ("sql", "table", "ids", "size", "fmt"),
    [
        ("SELECT 1", "", ["kb"], 10, "json"),
        ("SELECT * FROM multirag_t", "multirag_t", [], 10, "json"),
        ("SELECT * FROM multirag_t", "multirag_t", [" "], 10, "json"),
        ("SELECT * FROM multirag_t", "multirag_t", ["kb"], 0, "json"),
        ("SELECT * FROM multirag_t", "multirag_t", ["kb"], 1, "csv"),
        ("SELECT * FROM multirag_other", "multirag_t", ["kb"], 1, "json"),
        ("SELECT * FROM multirag_doc_meta_t", "multirag_doc_meta_t", ["kb"], 1, "json"),
    ],
)
def test_rejects_invalid_table_boundary_before_sql(sql: str, table: str, ids: list[str], size: int, fmt: str) -> None:
    conn: Any = MagicMock(spec=psycopg.Connection)
    with pytest.raises(ValueError):
        run_sql(conn, sql, table, ids, size, fmt)
    conn.execute.assert_not_called()
