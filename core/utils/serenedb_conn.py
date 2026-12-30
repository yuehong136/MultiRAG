#
#  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#
"""SereneDB document engine. Dedicated PostgreSQL-wire connections only."""

from __future__ import annotations

import html
import json
import math
import os
import re
import threading
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import batched
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import psycopg
from psycopg.conninfo import make_conninfo

from common import settings
from common.doc_store.doc_store_base import DocStoreConnection, FusionExpr, MatchDenseExpr, MatchExpr, MatchTextExpr, OrderByExpr

TEXT_COLUMNS = [
    "docnm_kwd",
    "doc_type_kwd",
    "title_tks",
    "title_sm_tks",
    "content_with_weight",
    "content_ltks",
    "content_sm_ltks",
    "important_tks",
    "question_tks",
    "create_time",
    "img_id",
    "knowledge_graph_kwd",
    "entity_kwd",
    "entity_type_kwd",
    "from_entity_kwd",
    "to_entity_kwd",
    "removed_kwd",
    "raptor_kwd",
    "group_id",
    "mom_id",
    "parent_id",
    "compile_kwd",
    "scope_kwd",
    "type_kwd",
    "slug_kwd",
    "title_kwd",
    "name_kwd",
    "page_type_kwd",
    "topic_kwd",
    "compilation_template_kind_kwd",
    "skill_kwd",
    "input_signature",
    "toc_kwd",
    "n_hop_with_weight",
]
ARRAY_COLUMNS = ["important_kwd", "question_kwd", "tag_kwd", "source_id", "entities_kwd", "doc_ids_kwd", "entity_names_kwd", "compilation_template_ids"]
INT_COLUMNS = ["pagerank_fea", "available_int", "weight_int", "raptor_layer_int", "_order_id", "chunk_order_int", "mention_count_int", "template_order"]
FLOAT_COLUMNS = ["create_timestamp_flt", "weight_flt", "rank_flt"]
JSON_COLUMNS = ["tag_feas", "position_int", "page_num_int", "top_int", "chunk_data", "metadata", "extra", "meta_fields"]

COLUMN_DDL = {
    "id": "VARCHAR PRIMARY KEY",
    "kb_id": "VARCHAR",
    "doc_id": "VARCHAR",
    **dict.fromkeys(TEXT_COLUMNS, "TEXT"),
    **dict.fromkeys(ARRAY_COLUMNS, "VARCHAR[]"),
    **dict.fromkeys(INT_COLUMNS, "INTEGER"),
    **dict.fromkeys(FLOAT_COLUMNS, "DOUBLE PRECISION"),
    **dict.fromkeys(JSON_COLUMNS, "JSON"),
}
DOC_META_DDL = {"id": "VARCHAR PRIMARY KEY", "kb_id": "VARCHAR", "meta_fields": "JSON"}
DOC_META_PREFIX = "multirag_doc_meta_"
DICTIONARY_NAME = "rf_scored_delim"
DICTIONARY_DDL = f"CREATE TEXT SEARCH DICTIONARY IF NOT EXISTS {DICTIONARY_NAME} (template = 'delimiter', delimiter = ' ', frequency = true, position = true, norm = true)"
FTS_COLUMNS = ["title_tks", "important_tks", "question_tks", "content_ltks"]
DEFAULTS = {"available_int": 1, "removed_kwd": "N", "_order_id": 0}
vector_column_pattern = re.compile(r"q_([1-9][0-9]{0,4})_vec")
_schema_lock = threading.Lock()


def _table(index_name: str | list[str], *, metadata: bool | None = None) -> str:
    if isinstance(index_name, list):
        if len(index_name) != 1:
            raise ValueError("one physical table required")
        index_name = index_name[0]
    meta = index_name.startswith(DOC_META_PREFIX)
    prefix = DOC_META_PREFIX if meta else "multirag_"
    if (metadata is not None and meta != metadata) or len(index_name) > (63 if meta else 59) or not re.fullmatch(prefix + r"[a-z0-9_]+", index_name):
        raise ValueError("invalid SereneDB table")
    return index_name


def _scope(ids: Sequence[str]) -> list[str]:
    if isinstance(ids, str) or not ids or any(not isinstance(key, str) or not key.strip() for key in ids):
        raise ValueError("dataset scope required")
    return list(dict.fromkeys(ids))


def _vector(value: Any, dimension: int) -> list[float]:
    if hasattr(value, "tolist"):
        value = value.tolist()
    if not isinstance(value, (tuple, list)) or not 0 < dimension <= 65535 or len(value) != dimension:
        raise ValueError("incorrect vector dimension")
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) or abs(x) > 3.4028234663852886e38 for x in value):
        raise ValueError("invalid vector value")
    return [float(x) for x in value]


def _l2_normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    return [v / norm for v in vector] if norm else list(vector)


def _column_value(name: str, value: Any) -> Any:
    if value is None:
        return None
    if name in JSON_COLUMNS:
        if isinstance(value, str):
            value = json.loads(value)
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if name in ARRAY_COLUMNS:
        values = [value] if isinstance(value, str) else value
        if not isinstance(values, (list, tuple)) or any(not isinstance(x, str) for x in values):
            raise ValueError("invalid array member")
        return list(values)
    return value


def _placeholder(name: str) -> str:
    if name in JSON_COLUMNS:
        return "%s::JSON"
    if name in ARRAY_COLUMNS:
        return "%s::VARCHAR[]"
    if match := vector_column_pattern.fullmatch(name.removesuffix("_n")):
        return f"%s::FLOAT[{int(match[1])}]"
    return "%s"


def _prepare_chunk_row(chunk: dict[str, Any], dataset_id: str) -> dict[str, Any]:
    if not isinstance(chunk.get("id"), str) or not chunk["id"].strip():
        raise ValueError("chunk id required")
    if chunk.get("kb_id", dataset_id) not in (dataset_id, [dataset_id]):
        raise ValueError("chunk dataset mismatch")
    values: dict[str, Any] = {**DEFAULTS, "kb_id": dataset_id}
    raw = chunk.get("extra", {})
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, dict):
        raise ValueError("invalid extra object")
    extra = dict(raw)
    for name, value in chunk.items():
        if name in ("kb_id", "extra"):
            continue
        if match := vector_column_pattern.fullmatch(name):
            vector = _vector(value, int(match[1]))
            values[name] = vector
            values[name + "_n"] = _l2_normalize(vector)
        elif name.endswith("_vec_n"):
            raise ValueError("reserved normalized vector")
        elif name in COLUMN_DDL:
            values[name] = _column_value(name, value)
        else:
            extra[name] = value
    if extra:
        values["extra"] = _column_value("extra", extra)
    return values


def _row_to_entity(row: dict[str, Any]) -> dict[str, Any]:
    result = {k: v for k, v in row.items() if v is not None and not k.endswith("_vec_n") and k != "extra"}
    for k, v in (row.get("extra") or {}).items():
        if k not in COLUMN_DDL and not k.startswith("_") and not k.endswith("_vec_n") and not vector_column_pattern.fullmatch(k):
            result[k] = v
    return result


@dataclass
class SearchResult:
    chunks: list[dict[str, Any]] = field(default_factory=list)
    total: int = 0
    aggregations: dict[str, list[tuple[str, int]]] = field(default_factory=dict)


def _connection_info() -> str:
    # A complete SERENEDB_DSN overrides all section values. Never fall back to
    # the application's PostgreSQL settings after a malformed override.
    url = os.environ.get("SERENEDB_DSN")
    try:
        if url:
            parsed = urlsplit(url)
            query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
            if (
                parsed.scheme not in {"postgresql", "postgres"}
                or not parsed.hostname
                or not parsed.username
                or len(parsed.path) < 2
                or parsed.fragment
                or query.keys() & {"host", "hostaddr", "port", "service", "password", "dbname", "user"}
            ):
                raise ValueError
            return make_conninfo(url, port=parsed.port or 7890, sslmode=query.get("sslmode", ["disable"])[0], connect_timeout=10)
        config = settings.SERENEDB
        if not config:
            raise ValueError
        return make_conninfo(
            host=config["host"],
            port=config["port"],
            user=config["user"],
            password=config["password"],
            dbname=config["db_name"],
            sslmode=config["sslmode"],
            connect_timeout=10,
        )
    except (ValueError, KeyError, psycopg.Error):
        raise ValueError("SereneDB connection configuration invalid") from None


class SereneDBConnection(DocStoreConnection):
    """A bounded pool owned by common.resources, shared by request threads."""

    def __init__(self) -> None:
        self._dsn = _connection_info()
        self._slots = threading.BoundedSemaphore(8)
        self._idle: list[psycopg.Connection[Any]] = []
        self._lock = threading.Lock()
        self._closed = False
        self.health()

    @contextmanager
    def _connection(self) -> Iterator[psycopg.Connection[Any]]:
        if not self._slots.acquire(timeout=10):
            raise TimeoutError("SereneDB pool busy")
        conn = None
        try:
            with self._lock:
                if self._closed:
                    raise RuntimeError("SereneDB connection pool closed")
                if self._idle:
                    conn = self._idle.pop()
            if conn is None:
                conn = psycopg.connect(self._dsn, autocommit=True, prepare_threshold=None)
            yield conn
        except psycopg.Error as exc:
            # Diagnostics may contain credentials, raw queries or indexed text.
            raise RuntimeError(f"SereneDB operation failed ({exc.sqlstate or 'connection'})") from None
        finally:
            try:
                if conn is not None:
                    with self._lock:
                        if not self._closed and not conn.closed and conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE and len(self._idle) < 2:
                            self._idle.append(conn)
                        else:
                            conn.close()
            finally:
                self._slots.release()

    def _run(self, sql: str, params: Sequence[Any] = (), fetch: bool = True) -> Any:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchall() if fetch and cur.description else cur.rowcount

    def db_type(self) -> str:
        return "serenedb"

    def health(self) -> dict[str, str]:
        if self._run("SELECT 1") != [(1,)]:
            raise RuntimeError("SereneDB health check failed")
        return {"type": self.db_type(), "status": "green"}

    def close(self) -> None:
        with self._lock:
            self._closed = True
            while self._idle:
                self._idle.pop().close()

    def _rows(self, statement: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with self._connection() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute(statement, params)
            return [_row_to_entity(row) for row in cur.fetchall()]

    def _table_exists(self, table: str) -> bool:
        return bool(self._run("SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() AND table_name=%s LIMIT 1", (table,)))

    def _dimension(self, table: str) -> int:
        cols = {row[0] for row in self._run("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=%s", (table,))}
        dimensions = [int(m[1]) for c in cols if (m := vector_column_pattern.fullmatch(c))]
        if not cols.issuperset(COLUMN_DDL) or len(dimensions) != 1 or f"q_{dimensions[0]}_vec_n" not in cols:
            raise ValueError("incompatible chunk schema")
        return dimensions[0]

    def create_idx(self, index_name: str | list[str], dataset_id: str, vector_size: int, parser_id: str | None = None) -> bool:
        table = _table(index_name, metadata=False)
        _scope([dataset_id])
        if type(vector_size) is not int or not 0 <= vector_size <= 65535:
            raise ValueError("invalid vector size")
        dim = vector_size or 1024
        fts = ", ".join(f"{name} {DICTIONARY_NAME}" for name in FTS_COLUMNS)
        columns = ", ".join(f"{name} {kind}" for name, kind in COLUMN_DDL.items())
        with _schema_lock:
            self._run(f"CREATE TABLE IF NOT EXISTS {table} ({columns}, q_{dim}_vec FLOAT[{dim}], q_{dim}_vec_n FLOAT[{dim}])", fetch=False)
            existing = self._dimension(table)
            if vector_size and existing != dim:
                raise ValueError("incompatible vector dimension")
            self._run(DICTIONARY_DDL, fetch=False)
            self._run(
                f"CREATE INDEX IF NOT EXISTS idx_{table} ON {table} USING inverted (id, {fts}, q_{existing}_vec_n ivf (metric = 'ip', quant = 'sq8')) WITH (optimize_top_k = 'bm25(1.2, 0.75)')",
                fetch=False,
            )
        return True

    def index_exist(self, index_name: str | list[str], dataset_id: str) -> bool:
        table = _table(index_name)
        if not self._table_exists(table):
            return False
        if table.startswith(DOC_META_PREFIX):
            return True
        self._dimension(table)
        return bool(self._run("SELECT 1 FROM pg_indexes WHERE schemaname=current_schema() AND tablename=%s AND indexname=%s", (table, "idx_" + table)))

    def delete_idx(self, index_name: str | list[str], dataset_id: str) -> bool:
        table = _table(index_name)
        if table.startswith(DOC_META_PREFIX) and dataset_id == "":
            self._run(f"DROP TABLE IF EXISTS {table}", fetch=False)
        else:
            self.delete({"kb_id": dataset_id}, table, dataset_id)
        return True

    def _get_filters(self, condition: dict[str, Any], dataset_ids: list[str], *, metadata: bool = False, include_unavailable: bool = False) -> tuple[str, list[Any]]:
        args: list[Any] = _scope(dataset_ids)
        clauses = ["kb_id IN (" + ",".join(["%s"] * len(args)) + ")"]
        if not metadata and not include_unavailable:
            clauses.append("COALESCE(available_int,1) = 1")
        fields = DOC_META_DDL if metadata else COLUMN_DDL
        for key, value in condition.items():
            if key in ("must_not", "exists"):
                if key == "must_not":
                    if not isinstance(value, dict) or set(value) != {"exists"}:
                        raise ValueError("invalid must_not filter")
                    value = value["exists"]
                if not isinstance(value, str) or value not in fields:
                    raise ValueError("invalid existence field")
                clauses.append(value + (" IS NULL" if key == "must_not" else " IS NOT NULL"))
                continue
            if key not in fields:
                raise ValueError("unsupported SereneDB filter")
            values = value if isinstance(value, (list, tuple)) else [value]
            if not values or any(not isinstance(v, (str, int, float)) or (isinstance(v, float) and not math.isfinite(v)) or (isinstance(v, str) and not v.strip()) for v in values):
                raise ValueError("invalid filter value")
            if key in {"id", "kb_id", "doc_id"} and any(not isinstance(v, str) for v in values):
                raise ValueError("invalid identifier filter")
            if key in ARRAY_COLUMNS:
                clauses.append("(" + " OR ".join(f"list_contains({key},%s)" for _ in values) + ")")
            else:
                expr = "COALESCE(available_int,1)" if key == "available_int" else key
                clauses.append(expr + " IN (" + ",".join(["%s"] * len(values)) + ")")
            args.extend(values)
        return " AND ".join(clauses), args

    def get(self, data_id: str, index_name: str | list[str], dataset_ids: list[str], *, include_unavailable: bool = False) -> dict[str, Any] | None:
        table = _table(index_name)
        where, args = self._get_filters({"id": data_id}, dataset_ids, metadata=table.startswith(DOC_META_PREFIX), include_unavailable=include_unavailable)
        if not self._table_exists(table):
            return None
        if not include_unavailable and not table.startswith(DOC_META_PREFIX):
            where += " AND COALESCE(removed_kwd,'N') <> 'Y' AND compile_kwd IS NULL"
        rows = self._rows(f"SELECT * FROM {table} WHERE {where}", args)
        return rows[0] if rows else None

    def source_parent(self, table: str, kb: str, doc: str, child: str, parent: str) -> dict[str, Any] | None:
        """Expand context only while its authorized child is live."""
        table = _table(table, metadata=False)
        if not all((kb, doc, child, parent)) or child == parent:
            raise ValueError("invalid parent scope")
        rows = self._rows(
            f"SELECT p.* FROM {table} p JOIN {table} c ON p.id=c.mom_id AND p.doc_id=c.doc_id AND p.kb_id=c.kb_id "
            "WHERE c.kb_id=%s AND c.doc_id=%s AND c.id=%s AND p.id=%s AND COALESCE(c.available_int,1)=1 "
            "AND c.compile_kwd IS NULL AND p.compile_kwd IS NULL AND COALESCE(c.removed_kwd,'N')<>'Y' AND COALESCE(p.removed_kwd,'N')<>'Y'",
            (kb, doc, child, parent),
        )
        return rows[0] if rows else None

    def _write_rows(self, table: str, rows: list[dict[str, Any]]) -> list[str]:
        groups: dict[tuple[str, ...], list[tuple[Any, ...]]] = {}
        ids: set[str] = set()
        for data in rows:
            if data["id"] in ids:
                raise ValueError("duplicate ID within batch")
            ids.add(data["id"])
            names = tuple(sorted(data))
            groups.setdefault(names, []).append(tuple(data[name] for name in names))
        with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            for columns, records in groups.items():
                setters = ", ".join(f"{key}=excluded.{key}" for key in columns if key != "id")
                template = "(" + ",".join(_placeholder(key) for key in columns) + ")"
                for batch in batched(records, 60000 // len(columns)):
                    params = [v for record in batch for v in record]
                    groups_sql = ",".join([template] * len(batch))
                    cur.execute(f"INSERT INTO {table} ({','.join(columns)}) VALUES {groups_sql} ON CONFLICT (id) DO UPDATE SET {setters} WHERE {table}.kb_id=excluded.kb_id", params)
                    if cur.rowcount != len(batch):
                        raise ValueError("cross-dataset overwrite refused")
        return []

    def insert(self, rows: list[dict], index_name: str | list[str], dataset_id: str) -> list[str]:
        table = _table(index_name)
        _scope([dataset_id])
        if not rows:
            return []
        if table.startswith(DOC_META_PREFIX):
            return self._insert_doc_meta(rows, table, dataset_id)
        data = [_prepare_chunk_row(row, dataset_id) for row in rows]
        dimensions = {int(m[1]) for row in data for key in row if (m := vector_column_pattern.fullmatch(key))}
        if len(dimensions) > 1:
            raise ValueError("mixed dimensions")
        if not self.index_exist(table, dataset_id):
            self.create_idx(table, dataset_id, next(iter(dimensions), 0))
        return self._write_rows(table, data)

    def document_chunk_count(self, document_id: str, index_name: str, dataset_id: str) -> int:
        table = _table(index_name, metadata=False)
        where, params = self._get_filters({"doc_id": document_id, "must_not": {"exists": "compile_kwd"}}, [dataset_id], include_unavailable=True)
        if not self._table_exists(table):
            return 0
        return int(self._run(f"SELECT COUNT(*) FROM {table} WHERE {where}", params)[0][0])

    def update(self, condition: dict, new_value: dict, index_name: str | list[str], dataset_id: str, *, allow_missing_index: bool = False) -> bool:
        table = _table(index_name, metadata=False)
        if not condition or not new_value:
            raise ValueError("missing update filter or patch")
        where, args = self._get_filters(condition, [dataset_id], include_unavailable=True)
        setters: list[str] = []
        params: list[Any] = []
        immutable = {"id", "doc_id", "kb_id"}
        for name, value in new_value.items():
            if name in {"add", "remove"}:
                if name == "remove" and isinstance(value, str):
                    value = {value: None}
                if not isinstance(value, dict) or not value:
                    raise ValueError("invalid list operation")
                for key, item in value.items():
                    if key in immutable or (key not in COLUMN_DDL and not vector_column_pattern.fullmatch(key)):
                        raise ValueError("invalid target")
                    if name == "remove" and item is None:
                        setters.append(f"{key}=NULL")
                        if vector_column_pattern.fullmatch(key):
                            setters.append(f"{key}_n=NULL")
                    elif key in ARRAY_COLUMNS and isinstance(item, str):
                        fn = "list_append" if name == "add" else "array_remove"
                        # A generic parameter in list_append can be evaluated twice by
                        # SereneDB 26.07.5. A typed element also preserves rowcount.
                        setters.append(f"{key}={fn}({key},%s::TEXT)")
                        params.append(item)
                    else:
                        raise ValueError("invalid array operation")
            elif match := vector_column_pattern.fullmatch(name):
                vector = _vector(value, int(match[1]))
                setters.extend((name + "=" + _placeholder(name), name + "_n=" + _placeholder(name)))
                params.extend((vector, _l2_normalize(vector)))
            elif name in COLUMN_DDL and name not in immutable:
                setters.append(f"{name}={_placeholder(name)}")
                params.append(_column_value(name, value))
            else:
                raise ValueError("invalid update field")
        if "doc_id" in condition and "compile_kwd" not in condition:
            where += " AND compile_kwd IS NULL"
            if new_value == {"available_int": 1}:
                # Parent rows supply context, never a second standalone match.
                parents, params = self._get_filters({"doc_id": condition["doc_id"]}, [dataset_id], include_unavailable=True)
                setters = [f"available_int=CASE WHEN id IN (SELECT mom_id FROM {table} WHERE {parents} AND compile_kwd IS NULL AND mom_id IS NOT NULL) THEN 0 ELSE 1 END"]
        if allow_missing_index and not self._table_exists(table):
            return True
        affected = self._run(f"UPDATE {table} SET {','.join(setters)} WHERE {where}", params + args, fetch=False)
        return affected > 0 or (allow_missing_index and affected == 0)

    def delete(self, condition: dict, index_name: str | list[str], dataset_id: str) -> int:
        table = _table(index_name)
        if not condition:
            raise ValueError("delete filter required")
        where, args = self._get_filters(condition, [dataset_id], metadata=table.startswith(DOC_META_PREFIX), include_unavailable=True)
        if not self._table_exists(table):
            return 0
        return int(self._run(f"DELETE FROM {table} WHERE {where}", args, fetch=False))

    def create_doc_meta_idx(self, index_name: str) -> bool:
        table = _table(index_name, metadata=True)
        columns = ", ".join(f"{k} {v}" for k, v in DOC_META_DDL.items())
        with _schema_lock:
            self._run(f"CREATE TABLE IF NOT EXISTS {table} ({columns})", fetch=False)
        return True

    def _insert_doc_meta(self, rows: list[dict], table: str, dataset_id: str) -> list[str]:
        data = []
        for row in rows:
            if not isinstance(row.get("id"), str) or not row["id"].strip() or row.get("kb_id") != dataset_id or not isinstance(row.get("meta_fields"), dict):
                raise ValueError("invalid document metadata")
            data.append({"id": row["id"], "kb_id": dataset_id, "meta_fields": _column_value("meta_fields", row["meta_fields"])})
        self.create_doc_meta_idx(table)
        return self._write_rows(table, data)

    def patch_meta_fields(self, index_name: str, doc_id: str, kb_id: str, changes: dict[str, Any], removed: list[str]) -> bool:
        table = _table(index_name, metadata=True)
        _scope([doc_id, kb_id])
        # SereneDB has no SELECT FOR UPDATE. Compare the exact stored JSON string
        # with the one read, retrying a racing editor without merging nested keys.
        for attempt in range(12):
            if attempt:
                time.sleep(0.002 * (1 << min(attempt - 1, 5)))
            with self._connection() as conn:
                try:
                    rows = conn.execute(f"SELECT kb_id,meta_fields::VARCHAR FROM {table} WHERE id=%s", (doc_id,)).fetchall()
                    if rows and rows[0][0] != kb_id:
                        raise ValueError("metadata dataset mismatch")
                    if not rows and not changes:
                        return True
                    raw = rows[0][1] if rows else "{}"
                    current = json.loads(raw)
                    if not isinstance(current, dict):
                        raise ValueError("invalid metadata object")
                    for name in removed:
                        current.pop(name, None)
                    current.update(changes)
                    payload = _column_value("meta_fields", current)
                    if not rows:
                        result = conn.execute(f"INSERT INTO {table}(id,kb_id,meta_fields) VALUES(%s,%s,%s::JSON) ON CONFLICT (id) DO NOTHING", (doc_id, kb_id, payload))
                    elif current:
                        result = conn.execute(f"UPDATE {table} SET meta_fields=%s::JSON WHERE id=%s AND kb_id=%s AND meta_fields::VARCHAR=%s::TEXT RETURNING id", (payload, doc_id, kb_id, raw))
                    else:
                        result = conn.execute(f"DELETE FROM {table} WHERE id=%s AND kb_id=%s AND meta_fields::VARCHAR=%s::TEXT RETURNING id", (doc_id, kb_id, raw))
                    if result.rowcount == 1:
                        return True
                except (psycopg.errors.SerializationFailure, psycopg.errors.UniqueViolation):
                    continue
        raise RuntimeError("concurrent metadata update did not settle")

    def iter_doc_metadata(self, index_name: str, kb_ids: list[str], doc_ids: list[str] | None = None) -> Iterator[tuple[str, dict[str, Any]]]:
        table = _table(index_name, metadata=True)
        where, args = self._get_filters({"id": doc_ids} if doc_ids is not None else {}, kb_ids, metadata=True)
        if not self._table_exists(table):
            return
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT id, meta_fields FROM {table} WHERE {where} ORDER BY id", args)
            while batch := cur.fetchmany(1000):
                for key, meta in batch:
                    if not isinstance(meta, dict):
                        raise ValueError("invalid metadata object")
                    yield key, meta

    def count_idx(self, index_name: str) -> int:
        table = _table(index_name, metadata=True)
        return int(self._run(f"SELECT COUNT(*) FROM {table}")[0][0])

    def sql(self, sql: str, fetch_size: int = 1024, format: str = "json", *, table_name: str = "", kb_ids: list[str] | None = None) -> dict[str, Any]:
        from core.utils.serenedb_sql import run_sql

        table = _table(table_name, metadata=False)
        scope = _scope(kb_ids or [])
        with self._connection() as connection:
            return run_sql(connection, sql, table, scope, fetch_size, format)

    def _fusion_search(self, table: str, where: str, values: list[Any], exprs: list[MatchExpr], limit: int) -> tuple[str, list[Any]]:
        """Score the authorized top-K, then join back to current base rows."""
        text = None
        dense = None
        fusion = None
        for expr in exprs:
            if isinstance(expr, MatchTextExpr) and text is None:
                text = expr
            elif isinstance(expr, MatchDenseExpr) and dense is None:
                dense = expr
            elif isinstance(expr, FusionExpr) and fusion is None:
                fusion = expr
            else:
                raise ValueError("unsupported SereneDB search expression")
        if not text and not dense:
            raise ValueError("missing retrieval expression")
        if fusion and (not text or not dense or fusion.method != "weighted_sum"):
            raise ValueError("invalid fusion")
        idx = f"idx_{table}"
        args: list[Any] = []
        ctes = []
        if text:
            raw = re.sub(r"\^[0-9.]+", " ", text.matching_text)
            tokens = " ".join(dict.fromkeys(re.sub(r'["()~*?:+\-]|\bAND\b|\bOR\b|\bNOT\b', " ", raw).split()))
            if not tokens:
                raise ValueError("empty full-text expression")
            top = text.topn or limit
            if type(top) is not int or top <= 0:
                raise ValueError("invalid lexical limit")
            # BM25 on a multi-column @@ disjunction silently returns no
            # rows on 26.07.5. Use the scored body column.
            ctes.append(f"lex AS (SELECT id, BM25({idx}.tableoid) AS s FROM {idx} WHERE {where} AND content_ltks @@ %s ORDER BY s DESC LIMIT {top})")
            args.extend([*values, tokens])
        if dense:
            match = vector_column_pattern.fullmatch(dense.vector_column_name)
            if not match or dense.distance_type.lower() not in {"cosine", "ip"}:
                raise ValueError("invalid vector expression")
            size = int(match[1])
            vector = _l2_normalize(_vector(dense.embedding_data, size))
            top = dense.topn or limit
            if type(top) is not int or top <= 0:
                raise ValueError("invalid vector limit")
            # The distance expression must remain the ANN ordering key.
            # A threshold in the same WHERE would turn this into a radius scan.
            ann = f"SELECT id, q_{size}_vec_n <#> %s::FLOAT[{size}] AS distance FROM {idx} WHERE {where} ORDER BY distance LIMIT {top}"
            args.extend([vector, *values])
            threshold = dense.extra_options.get("similarity")
            predicate = "distance IS NOT NULL"
            if threshold is not None:
                if type(threshold) not in (float, int) or not math.isfinite(threshold):
                    raise ValueError("invalid similarity threshold")
                predicate = "-distance >= %s::DOUBLE PRECISION"
                args.append(float(threshold))
            ctes.append(f"vec AS (SELECT id,-distance AS sim FROM ({ann}) candidates WHERE {predicate})")
        if text and dense:
            weights = (fusion.fusion_params if fusion else {}).get("weights", "0.05,0.95")
            lexical, semantic = map(float, weights.split(",") if isinstance(weights, str) else weights)
            if not all(math.isfinite(w) and w >= 0 for w in (lexical, semantic)) or not math.isfinite(lexical + semantic) or lexical + semantic == 0:
                raise ValueError("invalid fusion weights")
            w = semantic / (semantic + lexical)
            ctes.append("lexn AS (SELECT id,s/NULLIF(MAX(s) OVER (),0) AS sn FROM lex)")
            candidate = "SELECT COALESCE(l.id,v.id) AS id,COALESCE(l.sn,0)*%s::DOUBLE PRECISION+COALESCE(v.sim,0)*%s::DOUBLE PRECISION AS score FROM lexn l FULL OUTER JOIN vec v ON l.id=v.id"
            args.extend([1 - w, w])
        elif text:
            candidate = "SELECT id,s AS score FROM lex"
        else:
            candidate = "SELECT id,sim AS score FROM vec"
        # The inverted index is asynchronous. Reapply the original scope
        # before returning a row that was disabled or deleted meanwhile.
        ctes.append("ranked AS (" + candidate + ")")
        args.extend(values)
        return "WITH " + ",".join(ctes) + f" SELECT t.*, r.score+COALESCE(t.pagerank_fea,0)/100.0 AS _score FROM ranked r JOIN (SELECT * FROM {table} WHERE {where}) t ON r.id=t.id", args

    def search(
        self,
        select_fields: list[str],
        highlight_fields: list[str],
        condition: dict,
        match_expressions: list[MatchExpr],
        order_by: OrderByExpr,
        offset: int,
        limit: int,
        index_names: str | list[str],
        dataset_ids: list[str],
        agg_fields: list[str] | None = None,
        rank_feature: dict | None = None,
        *,
        include_unavailable: bool = False,
        dataset_indices: list[tuple[str, str]] | None = None,
    ) -> SearchResult:
        tables = list(dict.fromkeys(_table(t) for t in ([index_names] if isinstance(index_names, str) else index_names)))
        if not tables or offset < 0 or limit < 0:
            raise ValueError("invalid SereneDB search window")
        metadata = tables[0].startswith(DOC_META_PREFIX)
        if any(t.startswith(DOC_META_PREFIX) != metadata for t in tables) or (metadata and match_expressions):
            raise ValueError("invalid metadata selection")
        scope = dict.fromkeys(tables, dataset_ids)
        if dataset_indices is None and len(tables) > 1 and len(dataset_ids) > 1:
            physical = [index_names] if isinstance(index_names, str) else index_names
            dataset_indices = list(zip(physical, dataset_ids, strict=True))
        if dataset_indices is not None:
            if {index for index, _ in dataset_indices} != set(tables) or [kb for _, kb in dataset_indices] != dataset_ids:
                raise ValueError("SereneDB index authorization does not match selected datasets")
            scope = {table: [] for table in tables}
            owners: dict[str, str] = {}
            for index, kb in dataset_indices:
                if owners.setdefault(kb, index) != index:
                    raise ValueError("Ambiguous SereneDB dataset ownership")
                scope[index].append(kb)
        sort = []
        if match_expressions:
            sort.append("_score DESC")
        else:
            for name, direction in cast(list[tuple[str, int]], order_by.fields) if order_by else ():
                if name not in (DOC_META_DDL if metadata else COLUMN_DDL) or direction not in (0, 1):
                    raise ValueError("invalid sorting field")
                sort.append(name + (" DESC" if direction else " ASC"))
        sort.extend(("id", "kb_id"))
        branches = []
        params = []
        for table in tables:
            where, values = self._get_filters(condition, scope[table], metadata=metadata, include_unavailable=include_unavailable)
            if not metadata and not include_unavailable:
                where += " AND COALESCE(removed_kwd,'N') <> 'Y'"
                if "compile_kwd" not in condition:
                    where += " AND compile_kwd IS NULL"
            if not self._table_exists(table):
                continue
            if match_expressions:
                query, bound = self._fusion_search(table, where, values, match_expressions, offset + limit or 1024)
            else:
                query, bound = f"SELECT * FROM {table} WHERE {where}", values
            branches.append("(" + query + ")")
            params.extend(bound)
        if not branches:
            return SearchResult()
        union = " UNION ALL BY NAME ".join(branches)
        # id is the public key used by Dealer, so choose a single stable
        # candidate per id before the global offset and aggregate counts.
        if len(branches) > 1:
            union = f"SELECT * FROM ({union}) hits QUALIFY row_number() OVER (PARTITION BY id ORDER BY {','.join(sort)})=1"
        result = SearchResult()
        if not match_expressions:
            result.total = int(self._run(f"SELECT count(*) FROM ({union}) found", params)[0][0])
        self._aggregation(result, union, params, agg_fields or [])
        if not limit:
            return result
        projection = "*"
        if select_fields and "*" not in select_fields:
            names = ["id", "kb_id", *select_fields, *highlight_fields]
            allowed = DOC_META_DDL if metadata else COLUMN_DDL
            columns = {name for name in names if name in allowed or vector_column_pattern.fullmatch(name)}
            if not metadata:
                columns.add("extra")
            if match_expressions:
                columns.add("_score")
            projection = ",".join(sorted(columns))
        sql = f"SELECT {projection} FROM ({union}) matches ORDER BY {','.join(sort)} LIMIT %s OFFSET %s"
        result.chunks = self._rows(sql, [*params, limit, offset])
        if match_expressions:
            result.total = len(result.chunks)
        return result

    def _aggregation(self, result: SearchResult, query: str, params: list[Any], fields: list[str]) -> None:
        for name in fields:
            if name not in COLUMN_DDL:
                raise ValueError("invalid aggregation field")
            expr = f"unnest({name})" if name in ARRAY_COLUMNS else name
            rows = self._run(f"SELECT v, COUNT(*) FROM (SELECT {expr} AS v FROM ({query}) scoped) entries WHERE v IS NOT NULL GROUP BY v ORDER BY count(*) DESC, v", params)
            result.aggregations[name] = [(str(key), int(count)) for key, count in rows]

    def get_total(self, res: SearchResult) -> int:
        return res.total

    def get_doc_ids(self, res: SearchResult) -> list[str]:
        return [chunk["id"] for chunk in res.chunks]

    def get_fields(self, res: SearchResult, fields: list[str]) -> dict[str, dict]:
        return {c["id"]: {f: c[f] for f in fields if c.get(f) is not None} if fields and "*" not in fields else dict(c) for c in res.chunks}

    def get_highlight(self, res: SearchResult, keywords: list[str], field_name: str) -> dict[str, str]:
        out: dict[str, str] = {}
        terms = sorted({term for term in keywords if term}, key=len, reverse=True)
        if not terms:
            return out
        expression = re.compile("|".join(map(re.escape, terms)), flags=re.IGNORECASE)
        for row in res.chunks:
            text = row.get(field_name)
            if not isinstance(text, str):
                continue
            parts = []
            end = 0
            for hit in expression.finditer(text):
                parts.extend([html.escape(text[end : hit.start()]), "<em>", html.escape(hit[0]), "</em>"])
                end = hit.end()
            if parts:
                out[row["id"]] = "".join(parts) + html.escape(text[end:])
        return out

    def get_aggregation(self, res: SearchResult, field_name: str) -> list[tuple[str, int]]:
        if field_name in res.aggregations:
            return res.aggregations[field_name]
        counts: Counter[str] = Counter()
        for chunk in res.chunks:
            items = chunk.get(field_name)
            for value in items if isinstance(items, list) else [items]:
                if isinstance(value, str) and value.strip():
                    counts[value] += 1
        return sorted(counts.items(), key=lambda item: (-item[1], item[0]))
