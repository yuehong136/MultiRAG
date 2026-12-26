"""Task-local compilation workspace.

The worker stages a scoped snapshot here, then atomically publishes the
results under the task's SQL lock. Partial generations never overwrite live
pages. Native source rows are read-only and cannot be updated by the compiler.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from threading import Condition, RLock
from typing import Any

from common.doc_store.doc_store_base import MatchDenseExpr, OrderByExpr
from core.utils.compilation_index import CompilationIndex

Row = dict[str, Any]


def current_store() -> CompilationStore:
    return _ACTIVE.get()


def _matches(row: Row, condition: Row) -> bool:
    for key, expected in condition.items():
        actual = row.get(key)
        if isinstance(expected, list):
            if not any(v in expected for v in (actual if isinstance(actual, list) else [actual])):
                return False
        elif actual != expected:
            return False
    return True


def similarity(a: list[float | int], b: list[float | int]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    norm = math.sqrt(sum(x * x for x in a) * sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b, strict=True)) / norm if norm else 0.0


class CompilationStore:
    def __init__(self, tenant_id: str, kb_id: str, sources: list[Row], previous: list[Row], *, index: CompilationIndex | None = None) -> None:
        if not tenant_id or not kb_id or any(row.get("kb_id", kb_id) != kb_id or row.get("tenant_id", tenant_id) != tenant_id for row in [*sources, *previous]):
            raise ValueError("Invalid compilation scope")
        self.tenant_id = tenant_id
        self.kb_id = kb_id
        self.sources = {row["id"]: row for row in sources}
        self.rows = {row["id"]: row for row in previous}
        self._lock = RLock()
        self._rank_condition = Condition(self._lock)
        self._rank_readers = 0
        self.index = index
        self._retired: list[Row] = []
        # A concurrent publisher may retire the original parts immediately
        # after read(). Stage each selected row once and reuse only our own
        # private physical IDs until the logical row changes.
        self._physical: dict[str, Row] = {}

    @contextmanager
    def activate(self) -> Iterator[None]:
        token = _ACTIVE.set(self)
        try:
            yield
        finally:
            _ACTIVE.reset(token)
            with self._rank_condition:
                # A rank call reads immutable physical parts. Neither a
                # replacement nor cancellation may retire its snapshot early.
                self._rank_condition.wait_for(lambda: not self._rank_readers)
                self._retired.extend(self._physical.values())
                self._physical.clear()
                self._collect_retired()

    def _collect_retired(self) -> None:
        # Called under the workspace lock between native reader generations.
        # Never remove a vector that may still be in a rank request.
        if not self.index or self._rank_readers or not self._retired:
            return
        try:
            self.index.remove(self._retired)
        except (ConnectionError, TimeoutError):
            # Only private, idempotent physical IDs are retired here.
            # A second failure must abort publication.
            logging.warning("Retrying interrupted compilation snapshot cleanup")
            self.index.remove(self._retired)
        self._retired.clear()

    def _invalidate(self, key: str) -> None:
        if manifest := self._physical.pop(key, None):
            self._retired.append(manifest)

    def _guard(self, index: str, dataset: str | list[str]) -> None:
        if index != self.kb_id or dataset not in (self.kb_id, [self.kb_id]):
            raise PermissionError("Compilation outside the active dataset")

    def index_exist(self, index: str, dataset: str) -> bool:
        self._guard(index, dataset)
        return True

    def get(self, row_id: str, index: str, dataset_ids: list[str]) -> Row | None:
        self._guard(index, dataset_ids)
        with self._lock:
            return deepcopy(self.rows.get(row_id) or self.sources.get(row_id))

    def insert(self, documents: list[Row], index: str, dataset: str) -> list[str]:
        self._guard(index, dataset)
        with self._lock:
            for row in documents:
                if not row.get("compile_kwd") or not row.get("id") or row["id"] in self.sources or row.get("kb_id", dataset) != dataset or row.get("tenant_id", self.tenant_id) != self.tenant_id:
                    raise ValueError("Invalid compiled row")
            for r in documents:
                self._invalidate(r["id"])
            self.rows.update({r["id"]: {**deepcopy(r), "kb_id": dataset} for r in documents})
        return []

    def delete(self, condition: Row, index: str, dataset: str) -> int:
        self._guard(index, dataset)
        with self._lock:
            ids = [key for key, row in self.rows.items() if _matches(row, condition)]
            for key in ids:
                self._invalidate(key)
                del self.rows[key]
            return len(ids)

    def update(self, condition: Row, changes: Row, index: str, dataset: str) -> bool:
        self._guard(index, dataset)
        if "id" in changes:
            raise ValueError("Cannot change compiled row identity")
        with self._lock:
            matches = [{**row, **changes} for row in self.rows.values() if _matches(row, condition)]
            self.insert(matches, index, dataset)
            return bool(matches)

    def search(
        self,
        select_fields: list[str],
        highlight_fields: list[str],
        condition: Row,
        match_expressions: list[MatchDenseExpr],
        order_by: OrderByExpr,
        offset: int,
        limit: int,
        index: str,
        dataset_ids: list[str],
    ) -> list[Row]:
        self._guard(index, dataset_ids)
        with self._rank_condition:
            pool = self.sources if "id" in condition and "compile_kwd" not in condition else self.rows
            rows = [r for r in pool.values() if _matches(r, condition)]
            for field, direction in reversed(order_by.fields):
                rows.sort(key=lambda r: r.get(field, ""), reverse=bool(direction))
            native = self.index if match_expressions and self.index and self.index.native else None
            if native:
                self._collect_retired()
                fields = {expr.vector_column_name for expr in match_expressions}
                selected = [r for r in rows if any(r.get(field) for field in fields)]
                missing = [r for r in selected if r["id"] not in self._physical]
                if missing:
                    new = native.write(missing, rank_only=True)
                    self._physical.update({m["id"]: m for m in new})
                manifests = {r["id"]: self._physical[r["id"]] for r in selected}
                self._rank_readers += 1
        if native:
            try:
                for expr in match_expressions:
                    by_id = {r["id"]: r for r in rows if r.get(expr.vector_column_name)}
                    matches = native.rank([manifests[k] for k in by_id], list(expr.embedding_data), expr.topn, float(expr.extra_options.get("similarity", -1)))
                    rows = [{**by_id[m["id"]], "_score": m["_score"]} for m in matches]
                return rows[offset : offset + limit]
            finally:
                with self._rank_condition:
                    self._rank_readers -= 1
                    self._rank_condition.notify_all()
        for expr in match_expressions:
            scored = []
            for row in rows:
                vector = row.get(expr.vector_column_name)
                if vector:
                    score = similarity(vector, list(expr.embedding_data))
                    if score >= expr.extra_options.get("similarity", -1):
                        scored.append({**row, "_score": score})
            rows = sorted(scored, key=lambda r: r["_score"], reverse=True)[: expr.topn]
        return rows[offset : offset + limit]

    def get_fields(self, rows: list[Row], fields: list[str]) -> dict[str, Row]:
        return {r["id"]: {k: deepcopy(r[k]) for k in fields if k in r} for r in rows}


_ACTIVE: ContextVar[CompilationStore] = ContextVar("compilation_store")
