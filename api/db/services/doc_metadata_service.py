#
#  Copyright 2026 The MultiRAG Authors. All Rights Reserved.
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
"""
Document Metadata Service

Unified business entry-point for document metadata.
All callers MUST go through this service — never touch the store directly.

Storage is delegated to MetadataStore implementations:
- Milvus backend  → SqlMetadataStore   (independent SQL table)
- ES/Infinity     → EngineMetadataStore (docStoreConn sidecar index)
"""

import asyncio
import json
import logging
import math
import re
from collections.abc import Iterator
from contextlib import closing
from copy import deepcopy
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.db.db_models import Document, DocumentMetadata, Knowledgebase, Task
from api.db.services.metadata_store import MetadataStore
from api.db.services.metadata_store_sql import SqlMetadataStore
from api.db.services.table_discovery import active_ranges, task_owners
from common import settings
from common.metadata_utils import STREAMABLE_METADATA_OPERATORS, aggregate_metadata_rows, dedupe_list, stream_metadata_matches, valid_metadata_conditions
from core.utils.table_metadata import replace_owned_metadata

logger = logging.getLogger(__name__)

# ── singleton store instances ──────────────────────────────────────────────────

_sql_store: MetadataStore | None = None
_engine_store: MetadataStore | None = None


def _get_sql_store() -> MetadataStore:
    global _sql_store
    if _sql_store is None:
        from api.db.services.metadata_store_sql import SqlMetadataStore

        _sql_store = SqlMetadataStore()
    return _sql_store


def _get_engine_store() -> MetadataStore:
    global _engine_store
    if _engine_store is None:
        from api.db.services.metadata_store_engine import EngineMetadataStore

        _engine_store = EngineMetadataStore()
    return _engine_store


def _metadata_scalars(value: Any) -> Iterator[Any]:
    if isinstance(value, list):
        for item in value:
            yield from _metadata_scalars(item)
    elif value is not None:
        yield value


def _normalize_metadata_update_value(value: Any, value_type: str) -> Any:
    kind = value_type.strip().lower()
    if kind == "list":
        return list(_metadata_scalars(value))
    if kind in {"number", "time", "string"}:
        scalar = next(_metadata_scalars(value), None)
        if kind != "number":
            return "" if scalar is None else str(scalar)
        if scalar is None:
            return value
        if isinstance(scalar, str):
            scalar = scalar.strip()
            try:
                return int(scalar)
            except ValueError:
                try:
                    number = float(scalar)
                except ValueError:
                    return scalar
                return number if math.isfinite(number) else scalar
        return scalar
    return value


class DocMetadataService:
    """Unified service for managing document metadata."""

    # ── store selection ────────────────────────────────────────────────────────

    @staticmethod
    def _store() -> MetadataStore:
        if settings.DOC_ENGINE.lower() == "milvus":
            return _get_sql_store()
        return _get_engine_store()

    # ── index naming (kept for backward-compat references) ─────────────────────

    @staticmethod
    def _get_doc_meta_index_name(tenant_id: str) -> str:
        return f"multirag_doc_meta_{tenant_id}"

    # ── tenant / kb resolution ─────────────────────────────────────────────────

    @classmethod
    def _get_tenant_kb_for_doc(cls, db: Session, doc_id: str) -> tuple[str | None, str | None]:
        row = db.execute(select(Document.kb_id, Knowledgebase.tenant_id).join(Knowledgebase, Knowledgebase.id == Document.kb_id).where(Document.id == doc_id)).first()
        if not row:
            return None, None
        return row.tenant_id, row.kb_id

    @classmethod
    def _kb_tenant(cls, db: Session, kb_id: str) -> str | None:
        row = db.execute(select(Knowledgebase.tenant_id).where(Knowledgebase.id == kb_id)).first()
        return row.tenant_id if row else None

    # ── split combined values ──────────────────────────────────────────────────

    @classmethod
    def _split_combined_values(cls, meta_fields: dict[str, Any]) -> dict[str, Any]:
        """Split combined string values (e.g. '关羽、孙权' → ['关羽', '孙权'])."""
        if not meta_fields or not isinstance(meta_fields, dict):
            return meta_fields
        processed = {}
        for key, value in meta_fields.items():
            if isinstance(value, list):
                new_values = []
                for item in value:
                    if isinstance(item, str):
                        parts = re.split(r"[、,，;；|]+", item.strip())
                        parts = [p.strip() for p in parts if p.strip()]
                        new_values.extend(parts or [item])
                    else:
                        new_values.append(item)
                # A number and its text representation are distinct filters.
                seen: set[tuple[type, str]] = set()
                unique: list[Any] = []
                for item in new_values:
                    marker = (type(item), str(item))
                    if marker not in seen:
                        seen.add(marker)
                        unique.append(item)
                processed[key] = unique
            else:
                processed[key] = value
        return processed

    # ── public CRUD ────────────────────────────────────────────────────────────

    @classmethod
    def insert_document_metadata(cls, db: Session, doc_id: str, meta_fields: dict) -> bool:
        tenant_id, kb_id = cls._get_tenant_kb_for_doc(db, doc_id)
        if not tenant_id:
            logger.warning("Doc %s not found for metadata insertion", doc_id)
            return False
        meta_fields = cls._split_combined_values(meta_fields) or {}
        return cls._store().upsert(db, doc_id, tenant_id, kb_id, meta_fields)

    @classmethod
    def update_document_metadata(cls, db: Session, doc_id: str, meta_fields: dict) -> bool:
        tenant_id, kb_id = cls._get_tenant_kb_for_doc(db, doc_id)
        if not tenant_id:
            logger.warning("Doc %s not found for metadata update", doc_id)
            return False
        processed = cls._split_combined_values(meta_fields) or {}
        return cls._store().upsert(db, doc_id, tenant_id, kb_id, processed)

    @classmethod
    def delete_document_metadata(cls, db: Session, doc_id: str, kb_id: str, tenant_id: str | None = None) -> bool:
        # Get tenant_id from kb_id if not provided
        if tenant_id is None:
            tenant_id = cls._kb_tenant(db, kb_id)
            if not tenant_id:
                logger.warning("Knowledgebase %s not found for metadata deletion", kb_id)
                return False
        store = cls._store()
        result = store.delete(db, doc_id, tenant_id, kb_id)
        if result and not isinstance(store, SqlMetadataStore):
            from sqlalchemy import delete

            db.execute(delete(DocumentMetadata).where(DocumentMetadata.id == doc_id, DocumentMetadata.tenant_id == tenant_id, DocumentMetadata.kb_id == kb_id))
            db.commit()
        return result

    @classmethod
    def get_document_metadata(cls, db: Session, doc_id: str) -> dict:
        tenant_id, kb_id = cls._get_tenant_kb_for_doc(db, doc_id)
        if not tenant_id:
            return {}
        return cls._store().get(db, doc_id, tenant_id, kb_id)

    @classmethod
    def replace_table_metadata(cls, db: Session, doc_id: str, task_id: str, metadata: dict[str, list[Any]], *, discovery: dict[str, Any] | None = None) -> None:
        """Replace this task's contribution under the caller's document ownership lock.

        SQL state stays private, separate from user-visible filter values. Multiple row
        tasks merge, while replaced tasks disappear on the next successful parse.
        """
        tenant_id, kb_id = cls._get_tenant_kb_for_doc(db, doc_id)
        if not tenant_id or not kb_id:
            raise RuntimeError("Table metadata document disappeared.")
        store = cls._store()
        SqlMetadataStore.ensure_in_transaction(db, doc_id, tenant_id, kb_id)
        row = db.scalar(select(DocumentMetadata).where(DocumentMetadata.id == doc_id).with_for_update().execution_options(populate_existing=True))
        if row is None or row.tenant_id != tenant_id or row.kb_id != kb_id:
            raise RuntimeError("Table metadata state ownership could not be confirmed.")
        existing = cls.get_document_metadata(db, doc_id)
        state = row.table_metadata_state
        owners = db.scalar(select(task_owners()).where(Task.doc_id == doc_id))
        active, retained = active_ranges(owners, state.get("discovery", {}))
        if task_id not in active:
            raise RuntimeError("Table metadata task disappeared.")
        tasks = {key: value for key, value in state.get("tasks", {}).items() if key in retained}
        tasks[active[task_id]] = metadata
        merged, owned = replace_owned_metadata(existing, state.get("owned", {}), list(tasks.values()))
        engine_written = False
        try:
            if not isinstance(store, SqlMetadataStore):
                engine_written = True
                if not store.upsert(db, doc_id, tenant_id, kb_id, merged):
                    raise RuntimeError("Table metadata store rejected the write.")
            SqlMetadataStore.upsert_in_transaction(db, doc_id, tenant_id, kb_id, merged)
            row = db.get(DocumentMetadata, doc_id, populate_existing=True)
            if row is None:
                raise RuntimeError("Table metadata state write could not be confirmed.")
            updated = {"tasks": tasks, "owned": owned}
            if discovery is not None or "discovery" in state:
                from api.db.services.knowledgebase_service import KnowledgebaseService

                by_range = {key: value for key, value in state.get("discovery", {}).items() if key in retained}
                if discovery is not None:
                    by_range[active[task_id]] = {**discovery, "task_id": task_id}
                updated["discovery"] = by_range
                overlap = KnowledgebaseService.refresh_table_parser_fields(db, kb_id, doc_id, by_range)
                if overlap:
                    updated["legacy_columns"] = overlap
            row.table_metadata_state = updated
            db.commit()
        except BaseException:
            db.rollback()
            if engine_written and not store.upsert(db, doc_id, tenant_id, kb_id, existing):
                raise RuntimeError("Table metadata recovery failed.") from None
            raise

    @classmethod
    def delete_tenant_metadata_container(cls, tenant_id: str) -> bool:
        """Delete the tenant-scoped metadata container when the backend uses one."""
        return cls._store().delete_tenant_container(tenant_id)

    # ── batch read for N+1 avoidance ───────────────────────────────────────────

    @classmethod
    def get_metadata_for_documents(cls, db: Session, doc_ids: list[str] | None, kb_id: str) -> dict[str, dict]:
        """Return {doc_id: meta_fields} for a batch of documents.

        Avoids N+1 queries when populating document list responses.
        """
        store = cls._store()
        if doc_ids is None:
            tenant_id = cls._kb_tenant(db, kb_id)
            if not tenant_id:
                return {}
            return dict(store.list_by_kb_ids(db, tenant_id, [kb_id]))
        if not doc_ids:
            return {}
        if isinstance(store, SqlMetadataStore):
            return store.list_by_doc_ids(db, doc_ids, kb_id=kb_id)
        # Fallback: list by kb_ids and filter
        tenant_id = cls._kb_tenant(db, kb_id)
        if not tenant_id:
            return {}
        doc_ids_set = set(doc_ids)
        result: dict[str, dict] = {}
        for did, meta in store.list_by_kb_ids(db, tenant_id, [kb_id]):
            if did in doc_ids_set:
                result[did] = meta
        return result

    @classmethod
    async def get_metadata_for_documents_async(cls, db: AsyncSession, doc_ids: list[str] | None, kb_id: str) -> dict[str, dict]:
        store = cls._store()
        if isinstance(store, SqlMetadataStore):
            # TODO(async-phase4): the SQL store uses only the supplied session.
            return await db.run_sync(lambda session: cls.get_metadata_for_documents(session, doc_ids, kb_id))
        tenant_id = await db.run_sync(lambda session: cls._kb_tenant(session, kb_id))  # TODO(async-phase4)
        if not tenant_id or doc_ids == []:
            return {}

        def read_engine() -> dict[str, dict]:
            # Engine stores do not use SQL, but the shared interface accepts a
            # session. Keep it local to the worker; never share the request one.
            with Session() as session:
                rows = store.list_by_kb_ids(session, tenant_id, [kb_id])
            wanted = None if doc_ids is None else set(doc_ids)
            return {doc_id: meta for doc_id, meta in rows if wanted is None or doc_id in wanted}

        return await asyncio.to_thread(read_engine)

    # ── aggregate reads ────────────────────────────────────────────────────────

    @classmethod
    def get_flatted_meta_by_kbs(cls, db: Session, kb_ids: list[str]) -> dict:
        """Expanded aggregator — expands list values.

        Returns: {field: {value_str: [doc_ids]}} with original scalar types
        retained internally for membership filtering. The text view alone
        cannot distinguish a JSON number/boolean from identical text.
        """
        if not kb_ids:
            return {}
        if len(kb_ids) == 1:
            owner = cls._kb_tenant(db, kb_ids[0])
            if not owner:
                return {}
            groups = {owner: kb_ids}
        else:
            # Each authorized KB belongs to its owner's metadata index.
            groups = cls._metadata_groups(db, kb_ids)
            if not groups:
                return {}

        store = cls._store()
        doc_count = 0

        def rows() -> Iterator[tuple[str, dict[str, Any]]]:
            nonlocal doc_count
            for tenant_id, selected in groups.items():
                if isinstance(store, SqlMetadataStore):
                    with closing(store.iter_by_kb_ids(db, tenant_id, selected)) as stream:
                        for row in stream:
                            doc_count += 1
                            yield row
                else:
                    batch = store.list_by_kb_ids(db, tenant_id, selected)
                    doc_count += len(batch)
                    yield from batch

        with closing(rows()) as source:
            metadata = aggregate_metadata_rows(source)
        if doc_count >= 100_000:
            logger.warning("Large metadata scan across %d datasets returned %d documents", len(set(kb_ids)), doc_count)
        return metadata

    @staticmethod
    def _metadata_groups(db: Session, kb_ids: list[str]) -> dict[str, list[str]] | None:
        rows = db.execute(select(Knowledgebase.id, Knowledgebase.tenant_id).where(Knowledgebase.id.in_(kb_ids))).all()
        if {row.id for row in rows} != set(kb_ids):
            return None
        groups: dict[str, list[str]] = {}
        for row in rows:
            groups.setdefault(row.tenant_id, []).append(row.id)
        return groups

    @classmethod
    def _filter_engine_groups(cls, groups: dict[str, list[str]], filters: list[dict[str, Any]], logic: str) -> list[str] | None:
        from api.db.services.metadata_store_engine import EngineMetadataStore

        store = cls._store()
        if not isinstance(store, EngineMetadataStore):
            return None
        matches: dict[str, None] = {}
        for tenant_id, selected in groups.items():
            rows = store.filter_candidates(tenant_id, selected, filters, logic)
            if rows is None:
                # Mapping cannot prove field-presence pruning is lossless. Keep
                # only the KB predicate and evaluate original source values.
                index = store._index_name(tenant_id)
                query = {"bool": {"filter": [{"terms": {"kb_id": selected}}]}}
                rows = store.iter_metadata(index, selected, query)
            matches.update(dict.fromkeys(stream_metadata_matches(rows, filters, logic)))
        return list(matches)

    @classmethod
    def filter_doc_ids_by_meta_pushdown(cls, db: Session, kb_ids: list[str], filters: list[dict[str, Any]], logic: str = "and") -> list[str] | None:
        """Return exact IDs, or None for an explicitly unsupported execution path.

        SQL streams scoped rows; ES/Infinity prune candidates and verify raw
        source values. RPC/DB failures propagate, including partial scrolls.
        Comparison coercion and other engine types retain the aggregate fallback.
        Callers must authorize the complete KB selection before calling.
        """
        if not valid_metadata_conditions(filters) or not kb_ids:
            return []
        if not filters or any(flt.get("op") not in STREAMABLE_METADATA_OPERATORS for flt in filters):
            return None
        backend = settings.DOC_ENGINE.lower()
        if backend not in {"milvus", "elasticsearch", "infinity", "serenedb"}:
            return None
        groups = cls._metadata_groups(db, kb_ids)
        if groups is None:
            return []
        if backend in {"elasticsearch", "infinity", "serenedb"}:
            return cls._filter_engine_groups(groups, filters, logic)
        store = cls._store()
        if not isinstance(store, SqlMetadataStore):
            return None
        matches: dict[str, None] = {}
        for tenant_id, selected in groups.items():
            matches.update(dict.fromkeys(stream_metadata_matches(store.iter_by_kb_ids(db, tenant_id, selected), filters, logic)))
        return list(matches)

    @classmethod
    async def filter_doc_ids_by_meta_pushdown_async(cls, db: AsyncSession, kb_ids: list[str], filters: list[dict[str, Any]], logic: str = "and") -> list[str] | None:
        """Keep SQL inside run_sync and blocking engine RPCs in a worker thread."""
        if not valid_metadata_conditions(filters) or not kb_ids:
            return []
        if not filters or any(flt.get("op") not in STREAMABLE_METADATA_OPERATORS for flt in filters):
            return None
        if settings.DOC_ENGINE.lower() == "milvus":
            return await db.run_sync(lambda session: cls.filter_doc_ids_by_meta_pushdown(session, kb_ids, filters, logic))  # TODO(async-phase4)
        if settings.DOC_ENGINE.lower() not in {"elasticsearch", "infinity", "serenedb"}:
            return None
        groups = await db.run_sync(lambda session: cls._metadata_groups(session, kb_ids))  # TODO(async-phase4)
        return [] if groups is None else await asyncio.to_thread(cls._filter_engine_groups, groups, filters, logic)

    @classmethod
    def get_metadata_keys_by_kbs(cls, db: Session, kb_ids: list[str]) -> list[str]:
        keys: set[str] = set()
        for kb_id in dict.fromkeys(kb_ids):
            for meta in cls.get_metadata_for_documents(db, None, kb_id).values():
                keys.update(meta)
        return sorted(keys)

    @classmethod
    def get_metadata_summary(cls, db: Session, kb_id: str, doc_ids: list[str] | None = None) -> dict[str, Any]:
        """Return metadata summary with value frequencies and type inference."""

        def _type(value: Any) -> str | None:
            if value is None:
                return None
            if isinstance(value, list):
                return "list"
            if isinstance(value, bool):
                return "string"
            if isinstance(value, (int, float)):
                return "number"
            if re.match(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", str(value)):
                return "time"
            return "string"

        tenant_id = cls._kb_tenant(db, kb_id)
        if not tenant_id:
            return {}

        store = cls._store()
        if doc_ids and hasattr(store, "list_by_doc_ids") and callable(getattr(store, "list_by_doc_ids", None)):
            rows = list(store.list_by_doc_ids(db, doc_ids).items())
        else:
            rows = cls._store().list_by_kb_ids(db, tenant_id, [kb_id])
            if doc_ids:
                doc_ids_set = set(doc_ids)
                rows = [(did, meta) for did, meta in rows if did in doc_ids_set]

        summary: dict = {}
        type_counter: dict = {}

        for doc_id, fields in rows:
            if not isinstance(fields, dict):
                continue
            for k, v in fields.items():
                vt = _type(v)
                if vt:
                    type_counter.setdefault(k, {})[vt] = type_counter.get(k, {}).get(vt, 0) + 1
                for vv in _metadata_scalars(v):
                    summary.setdefault(k, {})[str(vv)] = summary.get(k, {}).get(str(vv), 0) + 1

        result = {}
        for k, v in summary.items():
            values = sorted(v.items(), key=lambda x: x[1], reverse=True)
            type_counts = type_counter.get(k, {})
            vtype = max(type_counts.items(), key=lambda x: x[1])[0] if type_counts else "string"
            result[k] = {"type": vtype, "values": values}
        return result

    @classmethod
    def _batch_tenant(cls, db: Session, kb_id: str, doc_ids: list[str]) -> str | None:
        tenant_id = cls._kb_tenant(db, kb_id)
        if tenant_id and set(db.scalars(select(Document.id).where(Document.kb_id == kb_id, Document.id.in_(doc_ids)))) != set(doc_ids):
            raise RuntimeError("Metadata batch contains documents outside the requested dataset.")
        return tenant_id

    @classmethod
    def batch_update_metadata(cls, db: Session, kb_id: str, doc_ids: list[str], updates: list[dict[str, Any]] | None = None, deletes: list[dict[str, Any]] | None = None) -> int:
        """Batch update/delete metadata fields across multiple documents."""
        updates = updates or []
        deletes = deletes or []
        if not doc_ids:
            return 0

        tenant_id = cls._batch_tenant(db, kb_id, doc_ids)
        if not tenant_id:
            return 0

        store = cls._store()
        if hasattr(store, "list_by_doc_ids") and callable(getattr(store, "list_by_doc_ids", None)):
            rows = list(store.list_by_doc_ids(db, doc_ids).items())
        else:
            rows = store.list_by_kb_ids(db, tenant_id, [kb_id])
            doc_ids_set = set(doc_ids)
            rows = [(did, meta) for did, meta in rows if did in doc_ids_set]

        def _norm(meta: Any) -> dict[str, Any]:
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except Exception:
                    return {}
            return meta if isinstance(meta, dict) else {}

        def _apply_updates(meta: dict[str, Any]) -> None:
            for upd in updates:
                key = upd.get("key")
                if not key:
                    continue
                new_value = _normalize_metadata_update_value(upd.get("value"), upd.get("valueType") or "")
                match_value = upd.get("match")
                match_provided = match_value is not None and match_value != ""
                if key not in meta:
                    if match_provided:
                        continue
                    meta[key] = dedupe_list(new_value) if isinstance(new_value, list) else new_value
                    continue
                if isinstance(meta[key], list):
                    if not match_provided:
                        meta[key] = dedupe_list(meta[key] + (new_value if isinstance(new_value, list) else [new_value]))
                    else:
                        new_list, replaced = [], False
                        for item in meta[key]:
                            if str(item) == str(match_value):
                                new_list.extend(new_value if isinstance(new_value, list) else [new_value])
                                replaced = True
                            else:
                                new_list.append(item)
                        if replaced:
                            meta[key] = dedupe_list(new_list)
                else:
                    if not match_provided:
                        meta[key] = new_value
                    elif str(meta[key]) == str(match_value):
                        meta[key] = new_value

        def _apply_deletes(meta: dict[str, Any]) -> None:
            for d in deletes:
                key = d.get("key")
                if not key or key not in meta:
                    continue
                value = d.get("value")
                if isinstance(meta[key], list):
                    if value is None:
                        del meta[key]
                    else:
                        new_list = [x for x in meta[key] if str(x) != str(value)]
                        if len(new_list) != len(meta[key]):
                            if new_list:
                                meta[key] = new_list
                            else:
                                del meta[key]
                else:
                    if value is None or str(meta[key]) == str(value):
                        del meta[key]

        # The batch read can be stale even when it reports no row. Compute a
        # key delta and let storage merge it into the current document atomically.
        snapshots = dict(rows)
        updated = 0
        for doc_id in dict.fromkeys(doc_ids):
            original = _norm(snapshots.get(doc_id))
            meta = deepcopy(original)
            _apply_updates(meta)
            _apply_deletes(meta)
            changes = {key: value for key, value in meta.items() if key not in original or original[key] != value}
            removed = [key for key in original if key not in meta]
            if not changes and not removed:
                continue
            if store.patch(db, doc_id, tenant_id, kb_id, cls._split_combined_values(changes), removed) is not True:
                raise RuntimeError(f"Metadata storage rejected the update for document {doc_id}.")
            updated += 1
        return updated
