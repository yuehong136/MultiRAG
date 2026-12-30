"""Immutable, private generations for the Python Skills core."""

from __future__ import annotations

import math
import re
import time
from itertools import batched
from typing import Any

from api.skills.search_types import FIELDS, IndexMatch, SkillSearchError
from common import settings
from core.utils.serenedb_conn import DICTIONARY_DDL, DICTIONARY_NAME, SereneDBConnection, _l2_normalize, _vector


def _tokens(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", text.casefold()))


class SereneDBSkillStore:
    @property
    def client(self) -> SereneDBConnection:
        # Share the application-owned pool. Skills must never fall back to
        # another backend if the selected connection is absent.
        store = settings.docStoreConn
        if not isinstance(store, SereneDBConnection):
            raise SkillSearchError("SEARCH_BACKEND_UNSUPPORTED", "SereneDB is not selected", False)
        return store

    @staticmethod
    def _name(name: str) -> str:
        if not re.fullmatch("skill_pycore_[0-9a-f]{32}", name):
            raise SkillSearchError("INVALID_INDEX_NAME", "Invalid Python core index name", False)
        return name

    def create(self, name: str, dimension: int) -> None:
        table = self._name(name)
        if type(dimension) is not int or not 1 <= dimension <= 32768:
            raise SkillSearchError("EMBEDDING_INVALID", "Invalid Skills vector size", False)
        if self.client._table_exists(table):
            raise SkillSearchError("INDEX_ALREADY_EXISTS", "A generation must use a new table", False)
        self.client._run(DICTIONARY_DDL, fetch=False)
        self.client._run(
            f"CREATE TABLE {table} (id VARCHAR PRIMARY KEY, version_id VARCHAR, skill_id VARCHAR, field_name VARCHAR, body TEXT, content_digest VARCHAR, tokens TEXT, embedding FLOAT[{dimension}], unit_vector FLOAT[{dimension}])",
            fetch=False,
        )
        self.client._run(
            f"CREATE INDEX idx_{table} ON {table} USING inverted (id,tokens {DICTIONARY_NAME},unit_vector ivf (metric = 'ip', quant = 'sq8')) WITH (optimize_top_k = 'bm25(1.2, 0.75)')", fetch=False
        )

    def insert(self, name: str, rows: list[dict[str, Any]]) -> None:
        table = self._name(name)
        if not rows:
            return
        dim = len(rows[0]["vector"])
        if not 1 <= dim <= 32768:
            raise SkillSearchError("EMBEDDING_INVALID", "Invalid Skills vector size", False)
        with self.client._connection() as conn, conn.transaction():
            for row in rows:
                if row["field"] not in FIELDS or len(row["text"].encode()) > 32768:
                    raise SkillSearchError("INDEX_WRITE_INVALID", "Invalid skill field or content size", False)
                vector = _vector(row["vector"], dim)
                if not any(vector):
                    raise SkillSearchError("EMBEDDING_INVALID", "Zero Skills vector", False)
                result = conn.execute(
                    f"INSERT INTO {table} VALUES (%s,%s,%s,%s,%s,%s,%s,%s::FLOAT[{dim}],%s::FLOAT[{dim}])",
                    (row["id"], row["version_id"], row["skill_id"], row["field"], row["text"], row["content_digest"], _tokens(row["text"]), vector, _l2_normalize(vector)),
                )
                if result.rowcount != 1:
                    raise SkillSearchError("INDEX_WRITE_INCOMPLETE", "Incomplete Skills generation")

    def seal(self, name: str, expected: list[dict[str, Any]]) -> None:
        table = self._name(name)
        if self.count(table) != len(expected):
            raise SkillSearchError("INDEX_VERIFY_FAILED", "Index count verification failed")
        for batch in batched(expected, 128, strict=False):
            ids = [row["id"] for row in batch]
            marks = ",".join(["%s"] * len(ids))
            actual = {key: values for key, *values in self.client._run(f"SELECT id,version_id,skill_id,field_name,body,content_digest,embedding FROM {table} WHERE id IN ({marks})", ids)}
            for row in batch:
                values = actual.get(row["id"])
                if (
                    not values
                    or values[:5] != [row[key] for key in ("version_id", "skill_id", "field", "text", "content_digest")]
                    or len(values[5]) != len(row["vector"])
                    or not all(math.isclose(a, b, rel_tol=1e-5, abs_tol=1e-7) for a, b in zip(values[5], row["vector"], strict=True))
                ):
                    raise SkillSearchError("INDEX_VERIFY_FAILED", "Index identity or vector verification failed")
        if not expected:
            return
        # Inverted indexes trail the transaction. Never publish a generation
        # which was verified only via its base table.
        deadline = time.monotonic() + 10
        first = expected[0]
        while time.monotonic() < deadline:
            if self.client._run(f"SELECT COUNT(*) FROM idx_{table}")[0][0] == len(expected) and self.search(name, first["field"], first["vector"], "vector", 1):
                return
            time.sleep(0.04)
        raise SkillSearchError("INDEX_VERIFY_FAILED", "Skills index did not become searchable")

    def search(self, name: str, field: str, query: str | list[float], mode: str, limit: int) -> list[IndexMatch]:
        table = self._name(name)
        idx = "idx_" + table
        if field not in FIELDS or type(limit) is not int or not 1 <= limit <= 16384:
            raise SkillSearchError("INVALID_SEARCH", "Invalid Skills field or limit", False)
        if mode == "keyword" and isinstance(query, str):
            terms = _tokens(query)
            if not terms:
                return []
            candidates = f"SELECT id,BM25({idx}.tableoid) AS score FROM {idx} WHERE field_name=%s AND tokens @@ %s ORDER BY score DESC LIMIT {limit}"
            params: list[Any] = [field, terms]
        elif mode == "vector" and isinstance(query, list) and 1 <= len(query) <= 32768:
            dim = len(query)
            vector = _l2_normalize(_vector(query, dim))
            candidates = f"SELECT id,-dist AS score FROM (SELECT id,unit_vector <#> %s::FLOAT[{dim}] AS dist FROM {idx} WHERE field_name=%s ORDER BY dist LIMIT {limit}) v"
            params = [vector, field]
        else:
            raise SkillSearchError("INVALID_SEARCH", "Invalid Skills query", False)
        # Join back to the committed table to exclude withdrawn versions.
        result = self.client._run(
            f"WITH ranked AS ({candidates}) SELECT d.version_id,d.skill_id,r.score,d.body FROM ranked r JOIN {table} d ON d.id=r.id WHERE d.field_name=%s ORDER BY r.score DESC,d.id", [*params, field]
        )
        return [IndexMatch(version, skill, float(score), body) for version, skill, score, body in result]

    def delete(self, name: str, version_ids: list[str] | None = None) -> None:
        table = self._name(name)
        if version_ids is None:
            self.client._run(f"DROP TABLE IF EXISTS {table}", fetch=False)
        elif version_ids and self.client._table_exists(table):
            marks = ",".join(["%s"] * len(version_ids))
            where = f"version_id IN ({marks})"
            self.client._run(f"DELETE FROM {table} WHERE {where}", version_ids, fetch=False)
            if self.client._run(f"SELECT 1 FROM {table} WHERE {where} LIMIT 1", version_ids):
                raise SkillSearchError("INDEX_DELETE_INCOMPLETE", "Skill records remain after deletion")

    def count(self, name: str) -> int:
        return int(self.client._run(f"SELECT COUNT(*) FROM {self._name(name)}")[0][0])
