"""Default/auto table metadata through worker build and a real SQL commit."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import Document, DocumentMetadata, Knowledgebase, Task
from api.db.services.doc_metadata_service import DocMetadataService
from api.db.services.document_task_service import SupersededDocumentTask, write_task_table_metadata
from common import settings
from core.app import table
from core.svr import task_executor as worker
from core.utils.table_metadata import TABLE_METADATA, TABLE_ROW_KEY, aggregate_table_doc_metadata, value_key


@pytest.mark.parametrize(("mode", "empty_rows"), [(None, 1), ("auto", 1), ("auto", 257)])
async def test_default_auto_worker_metadata_commits_lossless_values(bootstrapped_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch, mode: str | None, empty_rows: int) -> None:
    tenant, dataset, document, task_id = [uuid4().hex for _ in range(4)]
    config: dict[str, Any] = {} if mode is None else {"table_column_mode": mode}
    binary = b"title,country,score,notes\n" + b"First,Brazil,0,\n" * empty_rows + b"Second,Japan,2,Keep entire cell\n"
    expected = {
        "title": ["First", "Second"],
        "country": ["Brazil", "Japan"],
        "score": [0, 2],
        "notes": ["Keep entire cell"],
    }
    monkeypatch.setattr(settings, "DOC_ENGINE", "milvus")

    @contextmanager
    def scratch_db() -> Iterator[Session]:
        with Session(bootstrapped_engine) as db:
            yield db

    async def read(*args: Any, **kwargs: Any) -> bytes:
        return binary

    monkeypatch.setattr(table, "db_connection", scratch_db)
    monkeypatch.setattr(worker.File2DocumentService, "get_storage_address", lambda *a, **kw: ("controlled", "rows.csv"))
    monkeypatch.setattr(worker, "get_storage_binary", read)
    task: dict[str, Any] = {
        "id": task_id,
        "doc_id": document,
        "kb_id": dataset,
        "tenant_id": tenant,
        "name": "rows.csv",
        "location": "rows.csv",
        "size": len(binary),
        "from_page": 0,
        "to_page": empty_rows + 10,
        "language": "English",
        "parser_id": "table",
        "parser_config": {},
        "kb_parser_config": config.copy(),
    }
    try:
        with Session(bootstrapped_engine) as db:
            db.add(Knowledgebase(id=dataset, tenant_id=tenant, created_by=tenant, name="Auto table SQL scratch", embd_id="test", parser_config=config))
            db.add(Document(id=document, kb_id=dataset, created_by=tenant, name="rows.csv", parser_id="table", type="doc", run="1"))
            db.add(Task(id=task_id, doc_id=document, digest="auto-range", progress=0))
            db.commit()
            assert DocMetadataService.update_document_metadata(db, document, {"owner": "Ada", "country": ["manual"]})
        with Session(bootstrapped_engine) as db:
            chunks = await worker.build_chunks(task, lambda *a, **kw: None, db)
        assert len(chunks) == empty_rows + 1
        assert all(TABLE_METADATA not in ck and TABLE_ROW_KEY not in ck for ck in chunks)
        assert task["table_metadata"] == expected
        assert "table_column_names" not in task["kb_parser_config"]  # snapshot stays stale
        write_task_table_metadata(bootstrapped_engine, task_id, document, dataset, task["table_metadata"], discovery=task["table_discovery"])
        with Session(bootstrapped_engine) as reader:
            assert DocMetadataService.get_document_metadata(reader, document) == {"owner": "Ada", **expected, "country": ["manual", "Brazil", "Japan"]}
            state = reader.get(DocumentMetadata, document)
            assert state is not None and state.table_metadata_state["tasks"]["auto-range"] == expected
            kb = reader.get(Knowledgebase, dataset)
            assert kb is not None and kb.parser_config["table_column_names"] == ["title", "country", "score", "notes"]
    finally:
        with bootstrapped_engine.begin() as db:
            db.execute(sa.delete(DocumentMetadata).where(DocumentMetadata.id == document))
            db.execute(sa.delete(Task).where(Task.id == task_id))
            db.execute(sa.delete(Document).where(Document.id == document))
            db.execute(sa.delete(Knowledgebase).where(Knowledgebase.id == dataset))


def test_pipeline_aggregate_replacement_preserves_other_ranges_and_user_values(bootstrapped_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    tenant, dataset, doc, current, sibling, replacement = [uuid4().hex for _ in range(6)]
    # The Milvus configuration stores document metadata in PostgreSQL.
    monkeypatch.setattr(settings, "DOC_ENGINE", "milvus")
    columns = {"column_mode": "manual", "column_roles": {"country": "both", "score": "metadata", "title": "indexing"}}
    config: dict[str, Any] = {"Parser:source": {"spreadsheet": columns}}
    chunks: list[dict[str, Any]] = [{"chunk_data": {"country": place, "score": value, "title": "index only"}} for place, value in (("manual", 0), ("Brazil", False), ("Brazil", 0))]
    try:
        with Session(bootstrapped_engine) as db:
            db.add(Knowledgebase(id=dataset, tenant_id=tenant, created_by=tenant, name="Table pipeline scratch", embd_id="test"))
            db.add(Document(id=doc, kb_id=dataset, created_by=tenant, name="rows.csv", parser_id="table", type="doc", run="1"))
            db.add(Task(id=current, doc_id=doc, task_type="dataflow", digest="pipeline", progress=0))
            db.add(Task(id=sibling, doc_id=doc, digest="other-range", progress=0))
            db.commit()
            assert DocMetadataService.update_document_metadata(db, doc, {"owner": "Ada", "country": ["manual"]})
        write_task_table_metadata(bootstrapped_engine, sibling, doc, dataset, {"country": ["Japan"]})
        first = aggregate_table_doc_metadata(chunks, config)
        write_task_table_metadata(bootstrapped_engine, current, doc, dataset, first)
        with Session(bootstrapped_engine) as reader:
            result = DocMetadataService.get_document_metadata(reader, doc)
            assert set(result) == {"country", "owner", "score"}
            assert sorted(result["country"]) == ["Brazil", "Japan", "manual"]
            assert [value_key(item) for item in result["score"]] == ["0", "false"]
            assert result["owner"] == "Ada"
        with Session(bootstrapped_engine) as db:
            db.execute(sa.delete(Task).where(Task.id == current))
            db.add(Task(id=replacement, doc_id=doc, task_type="dataflow", digest="index-only", progress=0))
            db.commit()
        with pytest.raises(SupersededDocumentTask):
            write_task_table_metadata(bootstrapped_engine, current, doc, dataset, {"country": ["stale"]})
        columns["column_roles"] = {"country": "indexing", "score": "indexing", "title": "indexing"}
        updated = aggregate_table_doc_metadata(chunks, config)
        assert updated == {}
        write_task_table_metadata(bootstrapped_engine, replacement, doc, dataset, updated)
        with Session(bootstrapped_engine) as reader:
            assert DocMetadataService.get_document_metadata(reader, doc) == {"owner": "Ada", "country": ["manual", "Japan"]}
            state = reader.get(DocumentMetadata, doc)
            assert state is not None
            assert state.table_metadata_state["tasks"] == {"other-range": {"country": ["Japan"]}, "index-only": {}}
            assert state.table_metadata_state["owned"] == {"country": ["Japan"]}
    finally:
        with bootstrapped_engine.begin() as db:
            db.execute(sa.delete(DocumentMetadata).where(DocumentMetadata.id == doc))
            db.execute(sa.delete(Task).where(Task.doc_id == doc))
            db.execute(sa.delete(Document).where(Document.id == doc))
            db.execute(sa.delete(Knowledgebase).where(Knowledgebase.id == dataset))
