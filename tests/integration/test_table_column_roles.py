"""Actual settings -> row task -> parser -> Milvus and SQL metadata readback.

Only the embedding provider and model catalog boundary are controlled. HTTP,
file/object storage, queue, worker orchestration and retrieval storage are real.
"""

import asyncio
import copy
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import numpy as np
import pytest
import requests
import sqlalchemy as sa
from alembic import command
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from api.apps.services import dataset_search_service
from api.db import db_models
from api.db.db_models import Document, DocumentMetadata, Knowledgebase, Task
from api.db.services.doc_metadata_service import DocMetadataService
from api.db.services.document_task_service import SupersededDocumentTask, write_task_table_metadata
from api.db.services.file_service import FileService
from api.db.services.metadata_store_sql import SqlMetadataStore
from api.db.services.task_service import TaskService, prepare_parse_tasks
from common import settings
from core.nlp import search
from core.svr import task_executor as worker
from tests.support.database import scratch_database
from tests.support.document_parse_retirement import index_snapshot
from tests.support.document_parse_retirement import parse_api as parse_api
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api


class Encoder:
    max_length = 8192

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        return np.array([0.2] * 768), len(text)

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        return np.array([[0.2] * 768 for _ in texts]), len(texts)


def test_migration_preserves_existing_metadata(tmp_path: Path, alembic_cfg: Any) -> None:
    with scratch_database(tmp_path) as bootstrapped_engine:
        identifier = uuid4().hex
        with bootstrapped_engine.begin() as db:
            db.execute(sa.insert(DocumentMetadata).values(id=identifier, tenant_id=identifier, kb_id=identifier, meta_fields={"manual": ["keep"]}))
            alembic_cfg.attributes["connection"] = db
            command.stamp(alembic_cfg, "e7a9b1c3d5f0")
            command.downgrade(alembic_cfg, "d6f8a0b2c4e6")
            assert "table_metadata_state" not in {c["name"] for c in sa.inspect(db).get_columns("t_ai_document_metadata", schema="usr_ai")}
            command.upgrade(alembic_cfg, "e7a9b1c3d5f0")
        alembic_cfg.attributes.pop("connection", None)
        with bootstrapped_engine.begin() as db:
            row = db.execute(sa.select(DocumentMetadata.__table__).where(DocumentMetadata.id == identifier)).mappings().one()
            assert row["meta_fields"] == {"manual": ["keep"]} and row["table_metadata_state"] == {}
            db.execute(sa.delete(DocumentMetadata).where(DocumentMetadata.id == identifier))


@pytest.mark.parametrize("fault", [False, True])
def test_real_worker_table_config_and_metadata_filter(parse_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, fault: bool) -> None:
    env = parse_api
    headers = {"Authorization": f"Bearer {env['jwt']}"}
    base = env["base"] + "/api/v1/datasets/" + env["kb"]
    binary = b"title,country,score\nFirst article,Brazil,0\nSecond article,Japan,2\n"
    config = {"table_column_mode": "manual", "table_column_roles": {"title": "vectorize", "country": "metadata", "score": "both"}}
    response = requests.put(base, headers=headers, json={"chunk_method": "table", "parser_config": config}, timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0, response.text
    invalid = requests.put(base, headers=headers, json={"parser_config": {"table_column_roles": {"title": "invalid"}}}, timeout=30)
    assert invalid.status_code == 422
    with Session(env["engine"]) as db:
        kb = db.get(Knowledgebase, env["kb"])
        assert kb is not None and kb.parser_config["table_column_roles"]["title"] == "indexing"
        errors, files = FileService.upload_document(db, kb, [(binary, "news.csv")], env["owners"][0])
        assert errors == [] and len(files) == 1
        doc_id = files[0][0]["id"]
        assert DocMetadataService.update_document_metadata(db, doc_id, {"owner": "Ada", "country": ["manual"]})
    monkeypatch.setattr(worker, "get_model_config_by_type_and_name", lambda *a: {})
    monkeypatch.setattr(worker, "LLMBundle", lambda *a, **kw: Encoder())

    def parse() -> dict[str, Any]:
        result = requests.post(base + "/documents/parse", headers=headers, json={"document_ids": [doc_id]}, timeout=30)
        assert result.status_code == 200 and result.json()["code"] == 0, result.text
        with Session(env["engine"]) as db:
            identifier = db.scalar(sa.select(Task.id).where(Task.doc_id == doc_id, Task.progress < 1))
            assert identifier is not None
            task = TaskService.get_task(db, identifier)
            assert task is not None
            return task

    task = parse()
    before: dict[str, Any]
    with Session(env["engine"]) as db:
        before = copy.deepcopy(DocMetadataService.get_document_metadata(db, doc_id))
    original_upsert = SqlMetadataStore.upsert_in_transaction
    retrieval_engine = None
    if fault:

        def fail(*a: Any, **kw: Any) -> None:
            raise RuntimeError("controlled table metadata SQL failure")

        monkeypatch.setattr(SqlMetadataStore, "upsert_in_transaction", fail)
    try:
        with Session(env["engine"]) as db:
            if fault:
                with pytest.raises(RuntimeError, match="controlled table metadata SQL failure"):
                    asyncio.run(worker.do_handle_task(db, task))
            else:
                asyncio.run(worker.do_handle_task(db, task))
        rows = index_snapshot(env)
        assert len(rows) == 2
        assert all("country" not in row["content_with_weight"] for row in rows)
        assert all("title" not in row["chunk_data"] for row in rows)
        assert {row["chunk_data"]["country"] for row in rows} == {"Brazil", "Japan"}
        assert all(not any(key.startswith("__table_") for key in row) for row in rows)
        with Session(env["engine"]) as db:
            current = db.get(Task, task["id"])
            assert current is not None
            metadata = DocMetadataService.get_document_metadata(db, doc_id)
            if fault:
                assert metadata == before and current.progress < 1
                state = db.get(DocumentMetadata, doc_id)
                assert state is not None and state.table_metadata_state == {}
                return
            assert current.progress == 1
            assert metadata == {"owner": "Ada", "country": ["manual", "Brazil", "Japan"], "score": [0, 2]}
            assert db.get(Knowledgebase, env["kb"]).parser_config["table_column_names"] == ["title", "country", "score"]
            # Dataset role changes invalidate the real task reuse digest.
            old_digest = current.digest.partition(":ingest-tokens:")[0]
        filtered = requests.get(base + "/documents", headers=headers, params={"metadata": json.dumps({"country": ["Brazil"]})}, timeout=30)
        assert filtered.status_code == 200 and filtered.json()["code"] == 0, filtered.text
        assert [d["id"] for d in filtered.json()["data"]["docs"]] == [doc_id]
        assert filtered.json()["data"]["docs"][0]["meta_fields"]["score"] == [0, 2]
        absent = requests.get(base + "/documents", headers=headers, params={"metadata": json.dumps({"title": ["First article"]})}, timeout=30)
        assert absent.json()["code"] == 0 and absent.json()["data"]["total"] == 0

        @contextmanager
        def scratch_db() -> Iterator[Session]:
            with Session(env["engine"]) as session:
                yield session

        async def bundle(*args: Any, **kwargs: Any) -> Encoder:
            return Encoder()

        monkeypatch.setattr(search, "db_connection", scratch_db)
        retrieval_engine = create_async_engine(env["engine"].url, poolclass=NullPool)
        monkeypatch.setattr(db_models, "async_session_factory", async_sessionmaker(retrieval_engine, expire_on_commit=False))
        monkeypatch.setattr(dataset_search_service, "_bundle", bundle)
        query = {
            "question": "article",
            "search_mode": {"type": "dense"},
            "similarity_threshold": 0,
            "meta_data_filter": {"method": "manual", "manual": [{"key": "country", "op": "=", "value": "Brazil"}]},
        }
        retrieved = requests.post(base + "/search", headers=headers, json=query, timeout=30)
        assert retrieved.status_code == 200 and retrieved.json()["code"] == 0, retrieved.text
        assert retrieved.json()["data"]["total"] == 2
        assert {item["doc_id"] for item in retrieved.json()["data"]["chunks"]} == {doc_id}
        query["meta_data_filter"]["manual"][0]["key"] = "title"
        query["meta_data_filter"]["manual"][0]["value"] = "First article"
        excluded = requests.post(base + "/search", headers=headers, json=query, timeout=30)
        assert excluded.status_code == 200 and excluded.json()["code"] == 0, excluded.text
        assert excluded.json()["data"]["total"] == 0
        config["table_column_roles"] = {"title": "indexing", "country": "indexing", "score": "indexing"}
        saved = requests.put(base, headers=headers, json={"parser_config": config}, timeout=30)
        assert saved.json()["code"] == 0, saved.text
        with Session(env["engine"]) as db:
            doc = db.get(Document, doc_id)
            prepared, _ = prepare_parse_tasks(db, doc.to_dict(), env["kb"], doc.location, 0)
            assert prepared[0]["digest"] != old_digest
        reparsed = parse()
        with Session(env["engine"]) as db:
            asyncio.run(worker.do_handle_task(db, reparsed))
        with Session(env["engine"]) as db:
            assert DocMetadataService.get_document_metadata(db, doc_id) == {"owner": "Ada", "country": ["manual"]}
        assert all(row["chunk_data"] == {} for row in index_snapshot(env))
        # A superseded task cannot restore its old contribution.
        with pytest.raises(SupersededDocumentTask):
            write_task_table_metadata(env["engine"], task["id"], doc_id, env["kb"], {"country": ["forbidden"]})
        with Session(env["engine"]) as db:
            assert DocMetadataService.get_document_metadata(db, doc_id) == {"owner": "Ada", "country": ["manual"]}
        env["record_path"].with_suffix(".table-readback.json").write_text(json.dumps({"first_task": task["id"], "reparse_task": reparsed["id"], "rows": rows, "metadata": metadata}, default=str))
    finally:
        if retrieval_engine is not None:
            asyncio.run(retrieval_engine.dispose())
        monkeypatch.setattr(SqlMetadataStore, "upsert_in_transaction", original_upsert)
        with Session(env["engine"]) as db:
            db.execute(sa.delete(DocumentMetadata).where(DocumentMetadata.id == doc_id))
            db.commit()


def test_multiple_row_tasks_keep_manual_edits_and_reused_contributions(bootstrapped_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    tenant, dataset, document, first, second, reused = [uuid4().hex for _ in range(6)]
    monkeypatch.setattr(settings, "DOC_ENGINE", "milvus")
    try:
        with Session(bootstrapped_engine) as db:
            db.add(Knowledgebase(id=dataset, tenant_id=tenant, created_by=tenant, name="Table state scratch", embd_id="test"))
            db.add(Document(id=document, kb_id=dataset, created_by=tenant, name="rows.csv", parser_id="table", type="doc", run="1"))
            db.add_all([Task(id=first, doc_id=document, digest="first-range", progress=0), Task(id=second, doc_id=document, digest="second-range", progress=0)])
            db.commit()
            assert DocMetadataService.update_document_metadata(db, document, {"owner": "Ada", "country": ["manual"]})
        write_task_table_metadata(bootstrapped_engine, first, document, dataset, {"country": ["Brazil"], "notes": ["keep, entire; cell"]})
        write_task_table_metadata(bootstrapped_engine, second, document, dataset, {"country": ["Japan"]})
        with Session(bootstrapped_engine) as db:
            assert DocMetadataService.get_document_metadata(db, document)["country"] == ["manual", "Brazil", "Japan"]
            assert DocMetadataService.get_document_metadata(db, document)["notes"] == ["keep, entire; cell"]
            # An edit after aggregation remains independent of generated ownership.
            assert DocMetadataService.update_document_metadata(db, document, {"owner": "Bob", "country": ["manual", "Brazil", "Japan", "added"]})
            db.execute(sa.delete(Task).where(Task.id == first))
            db.add(Task(id=reused, doc_id=document, digest="first-range:ingest-tokens:9", progress=0))
            db.commit()
        # Reused task IDs retain the contribution identified by the parse digest.
        write_task_table_metadata(bootstrapped_engine, second, document, dataset, {"country": ["China"]})
        with Session(bootstrapped_engine) as db:
            metadata = DocMetadataService.get_document_metadata(db, document)
            assert metadata == {"owner": "Bob", "country": ["manual", "added", "Brazil", "China"], "notes": ["keep, entire; cell"]}
            db.execute(sa.delete(Task).where(Task.id == reused))
            db.commit()
        write_task_table_metadata(bootstrapped_engine, second, document, dataset, {})
        with Session(bootstrapped_engine) as db:
            assert DocMetadataService.get_document_metadata(db, document) == {"owner": "Bob", "country": ["manual", "added"]}
            before = copy.deepcopy(db.get(DocumentMetadata, document).table_metadata_state)
            db.execute(sa.update(Document).where(Document.id == document).values(run="2"))
            db.commit()
        with pytest.raises(SupersededDocumentTask):
            write_task_table_metadata(bootstrapped_engine, second, document, dataset, {"country": ["forbidden"]})
        with Session(bootstrapped_engine) as db:
            assert db.get(DocumentMetadata, document).table_metadata_state == before
            assert DocMetadataService.get_document_metadata(db, document) == {"owner": "Bob", "country": ["manual", "added"]}
    finally:
        with bootstrapped_engine.begin() as db:
            db.execute(sa.delete(DocumentMetadata).where(DocumentMetadata.id == document))
            db.execute(sa.delete(Task).where(Task.doc_id == document))
            db.execute(sa.delete(Document).where(Document.id == document))
            db.execute(sa.delete(Knowledgebase).where(Knowledgebase.id == dataset))


@pytest.mark.parametrize("existing_row", [False, True])
def test_manual_metadata_commit_survives_table_merge_race(bootstrapped_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch, existing_row: bool) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor, TimeoutError

    tenant, dataset, document, task = [uuid4().hex for _ in range(4)]
    monkeypatch.setattr(settings, "DOC_ENGINE", "milvus")
    parser_read = threading.Event()
    release_parser = threading.Event()
    manual_started = threading.Event()
    original_get = DocMetadataService.get_document_metadata

    def pause_after_read(db: Session, identifier: str) -> dict[str, Any]:
        result = original_get(db, identifier)
        if threading.current_thread().name.startswith("table-race"):
            parser_read.set()
            assert release_parser.wait(10), "parser release timed out"
        return result

    def manual_write() -> None:
        with Session(bootstrapped_engine) as db:
            manual_started.set()
            assert DocMetadataService.update_document_metadata(db, document, {"manual": ["keep"]})

    try:
        with Session(bootstrapped_engine) as db:
            db.add(Knowledgebase(id=dataset, tenant_id=tenant, created_by=tenant, name="Table race scratch", embd_id="test"))
            db.add(Document(id=document, kb_id=dataset, created_by=tenant, name="rows.csv", parser_id="table", type="doc", run="1"))
            db.add(Task(id=task, doc_id=document, digest="race-range", progress=0))
            db.commit()
            if existing_row:
                assert DocMetadataService.update_document_metadata(db, document, {})
        monkeypatch.setattr(DocMetadataService, "get_document_metadata", pause_after_read)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="table-race") as parser_pool, ThreadPoolExecutor(max_workers=1, thread_name_prefix="manual-race") as manual_pool:
            parse = parser_pool.submit(write_task_table_metadata, bootstrapped_engine, task, document, dataset, {"country": ["Brazil"]})
            try:
                assert parser_read.wait(10)
                manual = manual_pool.submit(manual_write)
                assert manual_started.wait(10)
                committed_before_parser = True
                try:
                    manual.result(timeout=0.3)
                except TimeoutError:
                    committed_before_parser = False
            finally:
                release_parser.set()
            parse.result(timeout=10)
            manual.result(timeout=10)
        with Session(bootstrapped_engine) as db:
            metadata = original_get(db, document)
            assert metadata.get("manual") == ["keep"], (committed_before_parser, metadata)
            assert not committed_before_parser, "manual upsert must serialize after the parser read/merge"
            state = db.get(DocumentMetadata, document).table_metadata_state
            assert state["tasks"]["race-range"] == {"country": ["Brazil"]}
    finally:
        release_parser.set()
        with bootstrapped_engine.begin() as db:
            db.execute(sa.delete(DocumentMetadata).where(DocumentMetadata.id == document))
            db.execute(sa.delete(Task).where(Task.id == task))
            db.execute(sa.delete(Document).where(Document.id == document))
            db.execute(sa.delete(Knowledgebase).where(Knowledgebase.id == dataset))


def test_failed_first_table_metadata_save_rolls_back_seed_row(bootstrapped_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    tenant, dataset, document, task = [uuid4().hex for _ in range(4)]
    monkeypatch.setattr(settings, "DOC_ENGINE", "milvus")

    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("controlled table state failure")

    try:
        with Session(bootstrapped_engine) as db:
            db.add(Knowledgebase(id=dataset, tenant_id=tenant, created_by=tenant, name="Table seed rollback scratch", embd_id="test"))
            db.add(Document(id=document, kb_id=dataset, created_by=tenant, name="rows.csv", parser_id="table", type="doc", run="1"))
            db.add(Task(id=task, doc_id=document, digest="failed-range", progress=0))
            db.commit()
        monkeypatch.setattr(SqlMetadataStore, "upsert_in_transaction", fail)
        with pytest.raises(RuntimeError, match="controlled table state failure"):
            write_task_table_metadata(bootstrapped_engine, task, document, dataset, {"country": ["Brazil"]})
        with bootstrapped_engine.connect() as db:
            assert db.scalar(sa.select(sa.func.count()).select_from(DocumentMetadata).where(DocumentMetadata.id == document)) == 0
            assert db.scalar(sa.select(Task.progress).where(Task.id == task)) == 0
    finally:
        with bootstrapped_engine.begin() as db:
            db.execute(sa.delete(DocumentMetadata).where(DocumentMetadata.id == document))
            db.execute(sa.delete(Task).where(Task.id == task))
            db.execute(sa.delete(Document).where(Document.id == document))
            db.execute(sa.delete(Knowledgebase).where(Knowledgebase.id == dataset))


@pytest.mark.parametrize("extension", ["csv", "xlsx"])
@pytest.mark.parametrize("duplicate", [False, True])
def test_upload_table_roles_survive_dataset_defaults_and_real_parse(parse_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, extension: str, duplicate: bool) -> None:
    from io import BytesIO

    import pandas as pd

    from tests.support.runtime_upload import read_object

    env = parse_api
    headers = {"Authorization": f"Bearer {env['jwt']}"}
    base = env["base"] + "/api/v1/datasets/" + env["kb"]
    defaults = {"table_column_mode": "manual", "table_column_roles": {"title": "metadata", "country": "indexing", "score": "indexing"}}
    result = requests.put(base, headers=headers, json={"chunk_method": "table", "parser_config": defaults}, timeout=30)
    assert result.status_code == 200 and result.json()["code"] == 0, result.text
    names = ["title", "title", "title_2"] if duplicate else ["title", "country", "score"]
    metadata_name, score_name = ("title_3", "title_2") if duplicate else ("country", "score")
    binary = ",".join(names).encode() + b"\nFirst article,Brazil,0\nSecond article,Japan,2\n"
    if extension == "xlsx":
        buffer = BytesIO()
        pd.DataFrame([["First article", "Brazil", 0], ["Second article", "Japan", 2]], columns=names).to_excel(buffer, index=False)
        binary = buffer.getvalue()
    before_objects = {obj.object_name for obj in env["storage"].list_objects(env["bucket"], recursive=True)}
    with Session(env["engine"]) as db:
        before_docs = list(db.scalars(sa.select(Document.id).where(Document.kb_id == env["kb"])))
    for invalid in [{"layout_recognize": "Plain Text"}, {"table_column_mode": "unknown"}, {"table_column_roles": {"title": "invalid"}}, None]:
        response = requests.post(base + "/documents", headers=headers, files={"file": ("rejected." + extension, binary)}, data={"parser_config": json.dumps(invalid)}, timeout=30)
        assert response.status_code == 200 and response.json()["code"] == 101, response.text
    assert {obj.object_name for obj in env["storage"].list_objects(env["bucket"], recursive=True)} == before_objects
    with Session(env["engine"]) as db:
        assert list(db.scalars(sa.select(Document.id).where(Document.kb_id == env["kb"]))) == before_docs
    override = {"table_column_mode": "manual", "table_column_roles": {"title": "indexing", metadata_name: "metadata", score_name: "both"}}
    response = requests.post(base + "/documents?return_raw_files=true", headers=headers, files={"file": ("roles." + extension, binary)}, data={"parser_config": json.dumps(override)}, timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0, response.text
    doc_id = response.json()["data"][0]["id"]
    with Session(env["engine"]) as db:
        doc = db.get(Document, doc_id)
        assert doc.parser_config["table_column_roles"] == override["table_column_roles"]
        assert doc.parser_config["table_column_overrides"] == override
        assert db.get(Knowledgebase, env["kb"]).parser_config["table_column_roles"] == defaults["table_column_roles"]
        assert read_object(env["storage"], env["bucket"], env["kb"] + "/" + doc.location) == binary
    monkeypatch.setattr(worker, "get_model_config_by_type_and_name", lambda *a: {})
    monkeypatch.setattr(worker, "LLMBundle", lambda *a, **kw: Encoder())
    parsed = requests.post(base + "/documents/parse", headers=headers, json={"document_ids": [doc_id]}, timeout=30)
    assert parsed.status_code == 200 and parsed.json()["code"] == 0, parsed.text
    with Session(env["engine"]) as db:
        identifier = db.scalar(sa.select(Task.id).where(Task.doc_id == doc_id, Task.progress < 1))
        assert identifier is not None
        task = TaskService.get_task(db, identifier)
        assert task is not None
        asyncio.run(worker.do_handle_task(db, task))
    with Session(env["engine"]) as db:
        metadata = DocMetadataService.get_document_metadata(db, doc_id)
        assert metadata == {metadata_name: ["Brazil", "Japan"], score_name: [0, 2]}
        assert db.get(Knowledgebase, env["kb"]).parser_config["table_column_names"] == ["title", metadata_name, score_name]
        assert db.get(Task, identifier).progress == 1
        assert db.get(Knowledgebase, env["kb"]).parser_config["table_column_roles"] == defaults["table_column_roles"]
    rows = index_snapshot(env)
    assert len(rows) == 2
    assert all(metadata_name not in row["content_with_weight"] for row in rows)
    assert {row["chunk_data"][metadata_name] for row in rows} == {"Brazil", "Japan"}
    assert all("title" not in row["chunk_data"] for row in rows)
    env["record_path"].with_suffix(".upload-table-readback.json").write_text(json.dumps({"document": doc_id, "task": identifier, "config": override, "metadata": metadata, "rows": rows}, default=str))
    with Session(env["engine"]) as db:
        db.execute(sa.delete(DocumentMetadata).where(DocumentMetadata.id == doc_id))
        db.commit()


def test_table_discovery_serializes_across_files_and_rolls_back_with_document_changes(bootstrapped_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from api.db.services.document_service import DocumentService
    from api.db.services.knowledgebase_service import KnowledgebaseService

    tenant, dataset, doc_a, doc_b, task_a, task_b = [uuid4().hex for _ in range(6)]
    monkeypatch.setattr(settings, "DOC_ENGINE", "milvus")
    original = KnowledgebaseService.refresh_table_parser_fields
    barrier = Barrier(2)

    def publish(db: Session, kb_id: str, doc_id: str, discovery: dict[str, dict[str, Any]]) -> dict[str, Any]:
        # Both writers have locked their own metadata rows.
        # Only the KB publication lock may serialize these independent tasks.
        barrier.wait(timeout=15)
        return original(db, kb_id, doc_id, discovery)

    def fail(db: Session, kb_id: str, doc_id: str, discovery: dict[str, dict[str, Any]]) -> None:
        original(db, kb_id, doc_id, discovery)
        db.flush()
        raise RuntimeError("controlled schema publication failure")

    def write(document: str, task: str, field: str) -> None:
        schema = {"field_map": {field: field}, "table_column_names": [field, "index_only"]}
        write_task_table_metadata(bootstrapped_engine, task, document, dataset, {field: [document]}, discovery=schema)

    def verify(expected: set[str]) -> None:
        with Session(bootstrapped_engine) as db:
            kb = db.get(Knowledgebase, dataset)
            assert kb is not None and kb.doc_num == 2
            assert kb.parser_config["field_map"] == {f: f for f in expected}
            assert sorted(kb.parser_config["table_column_names"]) == sorted(expected | {"index_only"})
            assert KnowledgebaseService.get_field_map(db, [dataset]) == kb.parser_config["field_map"]
            assert set(kb.parser_config) == {"field_map", "table_column_names", "table_column_mode"}

    try:
        with Session(bootstrapped_engine) as db:
            db.add(
                Knowledgebase(
                    id=dataset, tenant_id=tenant, created_by=tenant, name="Concurrent table files", embd_id="test", parser_id="table", parser_config={"table_column_mode": "manual"}, doc_num=2
                )
            )
            for doc, task in ((doc_a, task_a), (doc_b, task_b)):
                db.add(Document(id=doc, kb_id=dataset, created_by=tenant, name=doc + ".xlsx", parser_id="table", type="doc", run="1"))
                db.add(Task(id=task, doc_id=doc, digest="range", progress=0))
            db.commit()
        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
            patch.setattr(KnowledgebaseService, "refresh_table_parser_fields", staticmethod(publish))
            first = pool.submit(write, doc_a, task_a, "department")
            second = pool.submit(write, doc_b, task_b, "product")
            first.result(timeout=25)
            second.result(timeout=25)
        verify({"department", "product"})

        with monkeypatch.context() as patch:
            patch.setattr(KnowledgebaseService, "refresh_table_parser_fields", staticmethod(fail))
            with pytest.raises(RuntimeError, match="controlled schema publication failure"):
                write(doc_a, task_a, "uncommitted")
            with Session(bootstrapped_engine) as db, pytest.raises(RuntimeError, match="controlled schema publication failure"):
                DocumentService._delete_document_db_state(db, doc_b)
        verify({"department", "product"})
        with Session(bootstrapped_engine) as db:
            assert DocMetadataService.get_document_metadata(db, doc_a) == {"department": [doc_a]}
            assert db.get(Task, task_b) is not None and db.get(Document, doc_b) is not None
            db.execute(sa.update(Task).where(Task.id == task_a).values(digest="new-range"))
            db.commit()
        write(doc_a, task_a, "salary")
        verify({"salary", "product"})
        # Reclassifying the file's columns as indexing only removes SQL fields
        # while retaining selectable names and the other file's discovery.
        write_task_table_metadata(bootstrapped_engine, task_a, doc_a, dataset, {}, discovery={"field_map": {}, "table_column_names": ["salary"]})
        with Session(bootstrapped_engine) as db:
            kb = db.get(Knowledgebase, dataset)
            assert kb.parser_config["field_map"] == {"product": "product"}
            assert set(kb.parser_config["table_column_names"]) == {"salary", "index_only", "product"}
            db.execute(sa.update(Document).where(Document.id == doc_b).values(status="0"))
            db.commit()
            assert KnowledgebaseService.get_field_map(db, [dataset]) == {}
    finally:
        with bootstrapped_engine.begin() as db:
            db.execute(sa.delete(DocumentMetadata).where(DocumentMetadata.kb_id == dataset))
            db.execute(sa.delete(Task).where(Task.doc_id.in_([doc_a, doc_b])))
            db.execute(sa.delete(Document).where(Document.kb_id == dataset))
            db.execute(sa.delete(Knowledgebase).where(Knowledgebase.id == dataset))


def test_completed_legacy_table_keeps_known_columns_until_reparsed(bootstrapped_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.services.document_service import DocumentService
    from api.db.services.knowledgebase_service import KnowledgebaseService

    tenant, dataset, old, new, task = [uuid4().hex for _ in range(5)]
    monkeypatch.setattr(settings, "DOC_ENGINE", "milvus")
    config = {"field_map": {"country": "country"}, "table_column_names": ["country", "private"]}
    try:
        with Session(bootstrapped_engine) as db:
            db.add(Knowledgebase(id=dataset, tenant_id=tenant, created_by=tenant, name="Legacy columns", embd_id="test", parser_id="table", parser_config=config))
            db.add(Document(id=old, kb_id=dataset, created_by=tenant, name="legacy.xlsx", parser_id="table", type="doc", run="3"))
            db.add(Document(id=new, kb_id=dataset, created_by=tenant, name="new.xlsx", parser_id="table", type="doc", run="1"))
            db.add(Task(id=task, doc_id=new, digest="new", progress=0))
            db.commit()
        write_task_table_metadata(bootstrapped_engine, task, new, dataset, {"city": ["Osaka"]}, discovery={"field_map": {"city": "city"}, "table_column_names": ["city"]})
        with Session(bootstrapped_engine) as db:
            assert KnowledgebaseService.get_field_map(db, [dataset]) == {"country": "country", "city": "city"}
            assert set(db.get(Knowledgebase, dataset).parser_config["table_column_names"]) == {"country", "private", "city"}
        write_task_table_metadata(bootstrapped_engine, task, new, dataset, {"town": ["Kobe"]}, discovery={"field_map": {"town": "town"}, "table_column_names": ["town"]})
        with Session(bootstrapped_engine) as db:
            assert KnowledgebaseService.get_field_map(db, [dataset]) == {"country": "country", "town": "town"}
            assert DocumentService._delete_document_db_state(db, new) is not None
        with Session(bootstrapped_engine) as db:
            assert KnowledgebaseService.get_field_map(db, [dataset]) == {"country": "country"}
            assert set(db.get(Knowledgebase, dataset).parser_config["table_column_names"]) == {"country", "private"}
            db.execute(sa.update(Document).where(Document.id == old).values(run="1"))
            db.add(Task(id=old, doc_id=old, digest="changed", progress=0))
            db.commit()
        write_task_table_metadata(bootstrapped_engine, old, old, dataset, {}, discovery={"field_map": {}, "table_column_names": ["private"]})
        with Session(bootstrapped_engine) as db:
            assert KnowledgebaseService.get_field_map(db, [dataset]) == {}
            assert db.get(Knowledgebase, dataset).parser_config["table_column_names"] == ["private"]
    finally:
        with bootstrapped_engine.begin() as db:
            db.execute(sa.delete(DocumentMetadata).where(DocumentMetadata.kb_id == dataset))
            db.execute(sa.delete(Task).where(Task.doc_id.in_([old, new])))
            db.execute(sa.delete(Document).where(Document.kb_id == dataset))
            db.execute(sa.delete(Knowledgebase).where(Knowledgebase.id == dataset))


def test_legacy_columns_survive_shared_names_without_retaining_new_fields(bootstrapped_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.services.document_service import DocumentService
    from api.db.services.knowledgebase_service import KnowledgebaseService

    tenant, dataset, old, first, second = [uuid4().hex for _ in range(5)]
    monkeypatch.setattr(settings, "DOC_ENGINE", "milvus")
    original = {"country": "legacy country", "region": "region"}
    names = ["country", "region", "index_only"]
    shared = {"country": "current country", "city": "city"}

    def publish(doc: str, fields: dict[str, str], columns: list[str]) -> None:
        write_task_table_metadata(bootstrapped_engine, doc, doc, dataset, {}, discovery={"field_map": fields, "table_column_names": columns})

    def check(expected: dict[str, str], columns: set[str] | None = None) -> None:
        with Session(bootstrapped_engine) as db:
            assert KnowledgebaseService.get_field_map(db, [dataset]) == expected
            if columns is not None:
                config = db.get(Knowledgebase, dataset).parser_config
                assert set(config) == {"field_map", "table_column_names"}
                assert config["field_map"] == expected
                assert set(config["table_column_names"]) == columns

    def status(doc: str, value: str) -> None:
        with bootstrapped_engine.begin() as db:
            db.execute(sa.update(Document).where(Document.id == doc).values(status=value))

    try:
        with Session(bootstrapped_engine) as db:
            config = {"field_map": original, "table_column_names": names}
            db.add(Knowledgebase(id=dataset, tenant_id=tenant, created_by=tenant, name="Shared columns", embd_id="test", parser_id="table", parser_config=config, doc_num=3))
            for doc in (old, first, second):
                db.add(Document(id=doc, kb_id=dataset, created_by=tenant, name=doc + ".xlsx", parser_id="table", type="doc", run="3" if doc == old else "1"))
                if doc != old:
                    db.add(Task(id=doc, doc_id=doc, digest=doc, progress=0))
            db.commit()
        publish(first, shared, ["country", "city", "index_only"])
        check({**original, **shared}, {*names, "city"})
        status(first, "0")
        check(original)
        status(first, "1")
        check({**original, **shared})
        # Two tracked files share both a legacy column and a new column.
        publish(second, shared, ["country", "city", "index_only"])
        with Session(bootstrapped_engine) as db:
            assert DocumentService._delete_document_db_state(db, first) is not None
        check({**original, **shared}, {*names, "city"})
        publish(second, {"town": "town"}, ["town"])
        check({**original, "town": "town"}, {*names, "town"})
        # A disabled historical source is invisible but may be enabled again.
        status(old, "0")
        check({"town": "town"})
        publish(second, shared, ["country", "city", "index_only"])
        check(shared)
        with Session(bootstrapped_engine) as db:
            assert DocumentService._delete_document_db_state(db, second) is not None
        check({})
        status(old, "1")
        check(original, set(names))
        with Session(bootstrapped_engine) as db:
            db.execute(sa.update(Document).where(Document.id == old).values(run="1"))
            db.add(Task(id=old, doc_id=old, digest="reparsed", progress=0))
            db.commit()
        publish(old, {"town": "town"}, ["town"])
        check({"town": "town"}, {"town"})
    finally:
        with bootstrapped_engine.begin() as db:
            db.execute(sa.delete(DocumentMetadata).where(DocumentMetadata.kb_id == dataset))
            db.execute(sa.delete(Task).where(Task.doc_id.in_([old, first, second])))
            db.execute(sa.delete(Document).where(Document.kb_id == dataset))
            db.execute(sa.delete(Knowledgebase).where(Knowledgebase.id == dataset))


def test_clearing_ranges_hides_old_fields_but_completed_reuse_retains_them(bootstrapped_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.services.knowledgebase_service import KnowledgebaseService

    tenant, dataset, doc, a, b, reused, fresh_a, fresh_b = [uuid4().hex for _ in range(8)]
    monkeypatch.setattr(settings, "DOC_ENGINE", "milvus")

    def publish(task: str, field: str) -> None:
        schema = {"field_map": {field: field}, "table_column_names": [field]}
        write_task_table_metadata(bootstrapped_engine, task, doc, dataset, {field: [field]}, discovery=schema)

    def check(*fields: str) -> None:
        with Session(bootstrapped_engine) as db:
            assert KnowledgebaseService.get_field_map(db, [dataset]) == {field: field for field in fields}

    try:
        with Session(bootstrapped_engine) as db:
            db.add(Knowledgebase(id=dataset, tenant_id=tenant, created_by=tenant, name="Table generations", embd_id="test", parser_id="table"))
            db.add(Document(id=doc, kb_id=dataset, created_by=tenant, name=doc + ".xlsx", parser_id="table", type="doc", run="1"))
            db.add_all([Task(id=a, doc_id=doc, digest="a"), Task(id=b, doc_id=doc, digest="b")])
            db.commit()
            assert DocMetadataService.update_document_metadata(db, doc, {"owner": "Ada"})
        publish(a, "name")
        publish(b, "country")
        check("name", "country")
        with Session(bootstrapped_engine) as db:
            db.execute(sa.delete(Task).where(Task.id == b))
            db.add(Task(id=reused, doc_id=doc, digest="b:ingest-tokens:3", progress=1, chunk_ids="retained"))
            db.commit()
        check("name", "country")
        publish(a, "title")
        check("title", "country")
        with Session(bootstrapped_engine) as db:
            assert DocMetadataService.get_document_metadata(db, doc) == {"owner": "Ada", "title": ["title"], "country": ["country"]}
            # Identical parse options, but neither task retained its chunks.
            db.execute(sa.delete(Task).where(Task.doc_id == doc))
            db.add_all([Task(id=fresh_a, doc_id=doc, digest="a"), Task(id=fresh_b, doc_id=doc, digest="b")])
            db.commit()
        check()
        publish(fresh_a, "city")
        check("city")
        with Session(bootstrapped_engine) as db:
            assert DocMetadataService.get_document_metadata(db, doc) == {"owner": "Ada", "city": ["city"]}
            assert db.get(Knowledgebase, dataset).parser_config["table_column_names"] == ["city"]
            db.execute(sa.delete(Task).where(Task.doc_id == doc))
            db.commit()
        check()
    finally:
        with bootstrapped_engine.begin() as db:
            db.execute(sa.delete(DocumentMetadata).where(DocumentMetadata.kb_id == dataset))
            db.execute(sa.delete(Task).where(Task.doc_id == doc))
            db.execute(sa.delete(Document).where(Document.kb_id == dataset))
            db.execute(sa.delete(Knowledgebase).where(Knowledgebase.id == dataset))
