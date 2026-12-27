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
SqlMetadataStore — metadata persistence via independent SQL table (t_ai_document_metadata).

Used when the doc engine is Milvus.
"""

import logging
from collections.abc import Iterator
from typing import Any

from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from api.db.db_models import DocumentMetadata
from api.db.services.metadata_store import MetadataStore
from common.time_utils import current_timestamp, get_format_time

logger = logging.getLogger(__name__)


class SqlMetadataStore(MetadataStore):
    @staticmethod
    def ensure_in_transaction(db: Session, doc_id: str, tenant_id: str, kb_id: str) -> None:
        """Establish a stable row lock without replacing concurrent manual values.

        The unique-key conflict serializes first inserts too. The caller must read
        FOR UPDATE afterwards and commit only with the completed metadata/state.
        """
        now_ts, now_dt = current_timestamp(), get_format_time()
        db.execute(
            pg_insert(DocumentMetadata)
            .values(id=doc_id, tenant_id=tenant_id, kb_id=kb_id, meta_fields={}, create_time=now_ts, create_date=now_dt, update_time=now_ts, update_date=now_dt)
            .on_conflict_do_nothing(index_elements=["id"])
        )

    @staticmethod
    def upsert_in_transaction(db: Session, doc_id: str, tenant_id: str, kb_id: str, meta_fields: dict) -> None:
        """Participate in the caller's document transaction; never commit it."""
        now_ts = current_timestamp()
        now_dt = get_format_time()
        statement = (
            pg_insert(DocumentMetadata)
            .values(
                id=doc_id,
                tenant_id=tenant_id,
                kb_id=kb_id,
                meta_fields=meta_fields,
                create_time=now_ts,
                create_date=now_dt,
                update_time=now_ts,
                update_date=now_dt,
            )
            .on_conflict_do_update(index_elements=["id"], set_={"meta_fields": meta_fields, "update_time": now_ts, "update_date": now_dt})
        )
        identifiers = list(db.scalars(statement.returning(DocumentMetadata.id)))
        if identifiers != [doc_id]:
            raise RuntimeError("Document metadata write could not be confirmed.")
        db.flush()

    def get(self, db: Session, doc_id: str, tenant_id: str, kb_id: str) -> dict:
        row = db.get(DocumentMetadata, doc_id)
        if not row:
            return {}
        meta = row.meta_fields
        return meta if isinstance(meta, dict) else {}

    def upsert(self, db: Session, doc_id: str, tenant_id: str, kb_id: str, meta_fields: dict) -> bool:
        try:
            self.upsert_in_transaction(db, doc_id, tenant_id, kb_id, meta_fields)
            db.commit()
            return True
        except Exception as e:
            db.rollback()
            logger.error("SqlMetadataStore.upsert failed for doc %s: %s", doc_id, e)
            return False

    def patch(self, db: Session, doc_id: str, tenant_id: str, kb_id: str, changes: dict[str, Any], removed: list[str]) -> bool:
        try:
            # Conflict handling also serializes simultaneous first inserts.
            if changes:
                self.ensure_in_transaction(db, doc_id, tenant_id, kb_id)
            row = db.scalar(select(DocumentMetadata).where(DocumentMetadata.id == doc_id).with_for_update().execution_options(populate_existing=True))
            if row is None or row.tenant_id != tenant_id or row.kb_id != kb_id:
                raise RuntimeError("Metadata patch scope mismatch.")
            current = dict(row.meta_fields)
            for key in removed:
                current.pop(key, None)
            current.update(changes)
            # The parser's private state outlives the last user-visible field.
            if current or row.table_metadata_state:
                row.meta_fields = current
            else:
                db.delete(row)
            db.commit()
            return True
        except Exception:
            db.rollback()
            logger.exception("SqlMetadataStore.patch failed for doc %s", doc_id)
            return False

    def delete(self, db: Session, doc_id: str, tenant_id: str, kb_id: str) -> bool:
        try:
            db.execute(sa_delete(DocumentMetadata).where(DocumentMetadata.id == doc_id))
            db.commit()
            return True
        except Exception as e:
            db.rollback()
            logger.error("SqlMetadataStore.delete failed for doc %s: %s", doc_id, e)
            return False

    def iter_by_kb_ids(self, db: Session, tenant_id: str, kb_ids: list[str]) -> Iterator[tuple[str, dict[str, Any]]]:
        """Stream complete scoped rows, without a result-window cap or aggregate."""
        statement = select(DocumentMetadata.id, DocumentMetadata.meta_fields).where(DocumentMetadata.tenant_id == tenant_id, DocumentMetadata.kb_id.in_(kb_ids)).execution_options(yield_per=1000)
        result = db.execute(statement)
        try:
            for doc_id, fields in result:
                if isinstance(fields, dict):
                    yield doc_id, fields
        finally:
            result.close()

    def list_by_kb_ids(self, db: Session, tenant_id: str, kb_ids: list[str]) -> list[tuple[str, dict]]:
        stmt = select(DocumentMetadata.id, DocumentMetadata.meta_fields).where(DocumentMetadata.kb_id.in_(kb_ids))
        result: list[tuple[str, dict]] = []
        for row in db.execute(stmt).mappings():
            meta = row["meta_fields"] or {}
            if isinstance(meta, dict):
                result.append((row["id"], meta))
        return result

    def list_by_doc_ids(self, db: Session, doc_ids: list[str], kb_id: str | None = None) -> dict[str, dict]:
        if not doc_ids:
            return {}
        stmt = select(DocumentMetadata.id, DocumentMetadata.meta_fields).where(DocumentMetadata.id.in_(doc_ids))
        if kb_id is not None:
            stmt = stmt.where(DocumentMetadata.kb_id == kb_id)
        result: dict[str, dict] = {}
        for row in db.execute(stmt).mappings():
            meta = row["meta_fields"] or {}
            if isinstance(meta, dict):
                result[row["id"]] = meta
        return result
