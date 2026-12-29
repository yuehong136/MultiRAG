"""Bounded, read-only table answers on the selected tenant's chunk store."""

import re
from typing import Any

import psycopg
from psycopg import sql as pg

from common.doc_store.retrieval_sql import table_select


def run_sql(connection: psycopg.Connection[Any], sql: str, table_name: str, kb_ids: list[str], fetch_size: int, format: str) -> dict[str, Any]:
    if format != "json" or fetch_size < 1:
        raise ValueError("Expected JSON table results and a positive fetch size")
    if not re.fullmatch(r"multirag_[A-Za-z0-9_]{1,54}", table_name) or table_name.startswith("multirag_doc_meta_"):
        raise ValueError("Invalid SereneDB chunk table")
    if not kb_ids or any(not key.strip() for key in kb_ids):
        raise ValueError("SereneDB SQL requires a dataset scope")
    identifiers = list(dict.fromkeys(kb_ids))
    query = table_select(sql, table_name)
    # Shadow only the validated physical table. The visible row set is chosen
    # before projection, aggregation, ordering and any model-supplied limit.
    command = pg.SQL(
        """WITH {source} AS (
            SELECT * FROM public.{source} WHERE kb_id IN ({ids})
            AND COALESCE(available_int, 1) = 1 AND COALESCE(removed_kwd, 'N') <> 'Y'
        ) SELECT * FROM ({query}) AS answer LIMIT %s"""
    ).format(
        source=pg.Identifier(table_name),
        ids=pg.SQL(", ").join(pg.Placeholder() for _ in identifiers),
        query=pg.SQL(query.sql(comments=False).replace("%", "%%")),
    )
    if connection.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
        raise RuntimeError("SereneDB table retrieval requires an idle connection")
    connection.execute("BEGIN READ ONLY")
    try:
        connection.execute("SET LOCAL statement_timeout = '10s'")
        cursor = connection.execute(command, [*identifiers, min(fetch_size, 1024)])
        if not cursor.description:
            raise RuntimeError("Expected table retrieval columns")
        return {"columns": [{"name": column.name} for column in cursor.description], "rows": [list(row) for row in cursor.fetchall()]}
    finally:
        connection.rollback()
