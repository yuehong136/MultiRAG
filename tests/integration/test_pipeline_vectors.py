"""Document ingestion and real Milvus vector readback across classic and dataflow workers."""

import asyncio
import json
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import Document, Knowledgebase, PipelineOperationLog, Task, UserCanvas
from api.db.services.document_service import DocumentService
from api.db.services.task_service import TaskService
from common import settings
from common.constants import TaskStatus
from core.utils.redis_conn import REDIS_CONN
from tests.support.document_ingest import evidence, index_snapshot, post, source, tasks
from tests.support.document_ingest import ingest_api as ingest_api
from tests.support.document_parse_retirement import parse_api as parse_api
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api


@pytest.mark.parametrize("nullable", [False, True])
def test_pipeline_counts_distinct_indexed_chunks(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, nullable: bool) -> None:
    from core.flow.pipeline import Pipeline
    from core.svr import task_executor as worker

    env = ingest_api
    doc_id = env["b"]
    with Session(env["engine"]) as db:
        db.execute(sa.update(Document).where(Document.id == doc_id).values(pipeline_id=env["canvas"]))
        db.commit()
    assert post(env, [doc_id])["code"] == 0
    task_id = tasks(env, doc_id)[0]["id"]

    async def pipeline_output(*args: Any, **kwargs: Any) -> dict[str, Any]:
        bodies: list[dict[str, Any]] = [{"text": "x"}, {"text": "y"}, {"text": "x"}, {"text": "z"}, {"text": "y"}]
        if nullable:
            bodies[1] = {"text": None, "content_with_weight": "y"}
            bodies[3] = {"text": "z", "content_with_weight": None}
        return {"chunks": [{**body, "q_768_vec": [1.0] * 768} for body in bodies], "embedding_token_consumption": 17}

    class Encoder:
        max_length = 128

        def encode(self, texts: list[str]) -> tuple[list[list[float]], int]:
            assert texts == ["ok"]
            return [[1.0] * 768], 0

    terminal_reads: list[tuple[Any, ...]] = []
    publish = TaskService.update_progress

    def observe(db: Session, task_id: str, info: dict[str, Any]) -> Any:
        if info.get("progress") == 1:
            # Stop on the writer's side of the visibility boundary. A poller using
            # its own connection must see final counts, but no finished document.
            with Session(env["engine"]) as reader:
                reader.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
                DocumentService._sync_progress(reader, [{"id": doc_id}], strict=True)
                doc = reader.get_one(Document, doc_id)
                dataset = reader.get_one(Knowledgebase, env["kb"])
                task_row = reader.get_one(Task, task_id)
                terminal_reads.append((doc.run, task_row.progress, doc.chunk_num, doc.token_num, dataset.chunk_num, dataset.token_num, set(task_row.chunk_ids.split())))
        return publish(db, task_id, info)

    monkeypatch.setattr(TaskService, "update_progress", observe)
    monkeypatch.setattr(worker, "get_model_config_by_type_and_name", lambda *args: {})
    monkeypatch.setattr(worker, "LLMBundle", lambda *args, **kwargs: Encoder())
    monkeypatch.setattr(Pipeline, "run", pipeline_output)
    monkeypatch.setattr(worker.settings, "DOC_BULK_SIZE", 2)
    settings.docStoreConn.create_idx(env["collection"], env["kb"], 768)
    with Session(env["engine"]) as db:
        task = TaskService.get_task(db, task_id)
        assert task is not None
        task.update(task_type="dataflow", dataflow_id=env["canvas"], file=None)
        asyncio.run(worker.do_handle_task(db, task))
    rows = index_snapshot(env)
    assert sorted(row["content_with_weight"] for row in rows) == ["x", "y", "z"]
    ids = {row["pk"] for row in rows}
    assert len(ids) == 3 and all(ids)
    assert len(terminal_reads) == 1
    run, progress, *counts = terminal_reads[0]
    assert run == TaskStatus.RUNNING.value and 0 <= progress < 1
    assert counts == [3, 17, 3, 17, ids]
    with Session(env["engine"]) as db:
        DocumentService._sync_progress(db, [{"id": doc_id}], strict=True)
        doc, kb, task_row = db.get(Document, doc_id), db.get(Knowledgebase, env["kb"]), db.get(Task, task_id)
        assert doc is not None and kb is not None and task_row is not None
        assert (doc.chunk_num, doc.token_num, kb.chunk_num, kb.token_num) == (3, 17, 3, 17)
        assert task_row.progress == 1 and set(task_row.chunk_ids.split()) == ids
        assert doc.run == TaskStatus.DONE.value and doc.progress == 1
    evidence(env, "distinct-pipeline-chunks", {"chunks": sorted(ids), "tokens": 17})


@pytest.mark.parametrize("path", ["classic", "classic_blank", "dataflow"])
def test_embedding_batches_preserve_stored_vectors_and_token_ledgers(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    import numpy as np

    from core.flow.pipeline import Pipeline
    from core.svr import task_executor as worker

    env = ingest_api
    doc_id = env["b"]
    if path == "dataflow":
        with Session(env["engine"]) as db:
            db.execute(sa.update(Document).where(Document.id == doc_id).values(pipeline_id=env["canvas"]))
            db.commit()
    assert post(env, [doc_id])["code"] == 0
    task_id = tasks(env, doc_id)[0]["id"]
    calls: list[list[str]] = []
    contents = [str(i) for i in range(5)]
    normalized = contents.copy()
    toc_payload = json.dumps([{"title": "目录", "ids": ["body-chunk"]}], ensure_ascii=False)
    if path == "classic_blank":
        contents = ["0", "<table><tr><td></td></tr></table>", "\u00a0\u2003\u3000", " \t\n", "4"]
        normalized = ["0", "None", "None", "None", "4"]

    class Encoder:
        max_length = 128

        def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
            assert all(text.strip() for text in texts), "Provider rejects blank embedding inputs"
            calls.append(list(texts))
            return np.array([[float(t) if t.isdigit() else 10.0] * 768 for t in texts], dtype=np.float32), len(texts) * 3

    async def parsed(*args: Any) -> list[dict[str, Any]]:
        return [source(env, doc_id, text=text) for text in contents]

    async def pipeline_output(*args: Any, **kwargs: Any) -> dict[str, Any]:
        chunks = [{"text": text} for text in contents]
        chunks[0]["id"] = "body-chunk"
        chunks[-1].update(toc=toc_payload, content_with_weight=toc_payload, toc_kwd="toc", available_int=0)
        return {"chunks": chunks, "embedding_token_consumption": 7}

    monkeypatch.setattr(worker.settings, "EMBEDDING_BATCH_SIZE", 2)
    monkeypatch.setattr(worker, "get_model_config_by_type_and_name", lambda *args: {})
    monkeypatch.setattr(worker, "LLMBundle", lambda *args, **kwargs: Encoder())
    monkeypatch.setattr(worker, "build_chunks", parsed)
    monkeypatch.setattr(Pipeline, "run", pipeline_output)
    settings.docStoreConn.create_idx(env["collection"], env["kb"], 768)
    with Session(env["engine"]) as db:
        task = TaskService.get_task(db, task_id)
        assert task is not None
        task.update(task_type="dataflow" if path == "dataflow" else "", dataflow_id=env["canvas"], file=None, parser_config={"filename_embd_weight": 0.25})
        asyncio.run(worker.do_handle_task(db, task))
    rows = sorted(index_snapshot(env), key=lambda row: row["chunk_order_int"])
    assert len(rows) == 5
    assert [row["content_with_weight"] for row in rows] == (contents[:-1] + [toc_payload] if path == "dataflow" else contents)
    if path == "dataflow":
        assert rows[-1]["available_int"] == 0
        assert "toc" not in rows[-1]
        assert json.loads(rows[-1]["content_with_weight"])[0]["ids"] == [rows[0]["id"]]
    for i, row in enumerate(rows):
        content_vector = float(normalized[i]) if normalized[i].isdigit() else 10.0
        expected = i if path == "dataflow" else 2.5 + 0.75 * content_vector
        np.testing.assert_allclose(row["q_768_vec"], [expected] * 768)
        np.testing.assert_allclose(row["vector"], [expected] * 768)
    assert calls[-3:] == [normalized[:2], normalized[2:4], normalized[4:]]
    tokens = 22 if path == "dataflow" else 18
    with Session(env["engine"]) as db:
        doc, kb, task_row = db.get(Document, doc_id), db.get(Knowledgebase, env["kb"]), db.get(Task, task_id)
        assert doc is not None and kb is not None and task_row is not None
        assert (doc.chunk_num, doc.token_num, kb.chunk_num, kb.token_num) == (5, tokens, 5, tokens)
        assert task_row.progress == 1
    evidence(env, "embedding-batches", {"path": path, "calls": calls, "tokens": tokens, "readback": rows})


def test_pipeline_worker_preserves_registered_binding_and_recalls_mixed_vectors(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    import numpy as np
    from pymilvus import MilvusClient

    from api.db.db_models import TenantModel, TenantModelInstance, TenantModelProvider
    from common.config_utils import CONFIGS
    from core.flow.pipeline import Pipeline
    from core.svr import task_executor as worker
    from tests.support.registered_model import register_model

    env = ingest_api
    doc_id, owner = env["b"], env["owners"][0]
    with Session(env["engine"]) as db:
        model = register_model(db, tenant_id=owner, provider_name="fixture-" + doc_id, model_name="controlled-embedding", model_types=("embedding",))
        registered, instance, provider = model.id, model.instance_id, model.provider_id
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == env["kb"]).values(tenant_embd_id=registered))
        db.execute(
            sa.update(Document)
            .where(Document.id == doc_id)
            .values(pipeline_id=env["canvas"], parser_config={"enable_metadata": True, "built_in_metadata": [{"key": "file_name"}, {"key": "update_time"}]})
        )
        db.commit()

    def cleanup_model() -> None:
        with Session(env["engine"]) as db:
            db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == env["kb"]).values(tenant_embd_id=None))
            db.execute(sa.delete(TenantModel).where(TenantModel.id == registered))
            db.execute(sa.delete(TenantModelInstance).where(TenantModelInstance.id == instance))
            db.execute(sa.delete(TenantModelProvider).where(TenantModelProvider.id == provider))
            db.commit()
        with Session(env["engine"]) as db:
            assert db.get(TenantModel, registered) is None

    request.addfinalizer(cleanup_model)
    assert post(env, [doc_id])["code"] == 0
    task_id = tasks(env, doc_id)[0]["id"]
    calls: list[list[str]] = []
    existing = [1.0, 0.0] + [0.0] * 766
    generated = [0.0, 1.0] + [0.0] * 766

    async def output(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "chunks": [
                {"text": "already encoded", "q_768_vec": existing, "keywords": "one，two;three | one", "questions": " Q1, Q2?\r\n\nQ3?  ", "summary": "source summary"},
                {"text": "encode this", "metadata": {"category": "mixed"}},
            ],
            "embedding_token_consumption": 4,
        }

    class Encoder:
        max_length = 512

        def __init__(self, db: Session, tenant: str, config: dict[str, Any], **kwargs: Any) -> None:
            assert tenant == owner and config["id"] == registered and config["mdl_type"] == "embedding"

        def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
            calls.append(texts)
            return np.array([generated] * len(texts)), 3

    monkeypatch.setattr(Pipeline, "run", output)
    monkeypatch.setattr(worker, "LLMBundle", Encoder)
    monkeypatch.setattr(worker, "UNACKED_ITERATOR", None)
    monkeypatch.setattr(worker, "CONSUMER_NAME", env["queue"])
    monkeypatch.setattr(worker.settings, "get_svr_queue_names", lambda: [env["queue"]])
    asyncio.run(worker.handle_task())
    assert calls == [["ok"], ["encode this"]]
    rows = sorted(index_snapshot(env), key=lambda row: row["chunk_order_int"])
    assert [row["content_with_weight"] for row in rows] == ["already encoded", "encode this"]
    assert rows[0]["important_kwd"] == ["one", "two", "three"]
    assert rows[0]["question_kwd"] == ["Q1, Q2?", "Q3?"]
    assert not {"keywords", "questions", "summary"}.intersection(rows[0])
    config = CONFIGS["milvus"]
    reader = MilvusClient(uri=config["hosts"], user=config.get("username", ""), password=config.get("password", ""), db_name=config.get("db_name") or "default")
    try:
        for field in ("vector", "q_768_vec"):
            np.testing.assert_allclose([row[field] for row in rows], [existing, generated])
            hits = reader.search(
                collection_name=env["collection"],
                data=[generated],
                anns_field=field,
                filter=f'doc_id == "{doc_id}" and kb_id == "{env["kb"]}" and available_int == 1',
                limit=1,
                consistency_level="Strong",
            )
            assert hits[0][0]["pk"] == rows[1]["pk"]
    finally:
        reader.close()
    with Session(env["engine"]) as db:
        from api.db.services.doc_metadata_service import DocMetadataService

        metadata = DocMetadataService.get_document_metadata(db, doc_id)
        assert metadata and metadata["file_name"] == "b.txt" and metadata["update_time"] and metadata["category"] == "mixed"
        doc = db.get(Document, doc_id)
        assert doc and (doc.chunk_num, doc.token_num) == (2, 7)
        assert db.get(Task, task_id).progress == 1
        assert db.scalar(sa.select(PipelineOperationLog).where(PipelineOperationLog.document_id == doc_id)).progress == 1
    evidence(env, "mixed-vectors", {"calls": calls, "task": task_id, "model": registered, "retrieved": rows[1]["pk"]})


def _compiler_flow() -> dict[str, Any]:
    steps = {
        "File": {},
        "Parser:initial": {"setups": {"text&code": {"output_format": "json", "suffix": ["txt"], "preprocess": ["main_content"]}}},
        "TokenChunker:fixture": {"delimiter_mode": "token_size", "chunk_token_size": 512},
        "Extractor:fixture": {"enable_metadata": 0, "metadata": []},
        "Compiler:fixture": {"compilation_template_group_id": "fixture-group", "llm_id": "a" * 32},
        "Tokenizer:fixture": {"search_method": ["embedding", "full_text"], "filename_embd_weight": 0.1, "fields": "text"},
    }
    keys = list(steps)
    return {
        "components": {
            key: {"obj": {"component_name": key.split(":")[0], "params": params}, "upstream": keys[i - 1 : i], "downstream": keys[i + 1 : i + 2]} for i, (key, params) in enumerate(steps.items())
        },
        "path": [],
    }


def test_saved_pipeline_compiles_the_indexed_source(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    import numpy as np

    from api.db.db_models import CompilationRow, CompilationTemplateGroup, UserCanvas
    from api.db.services.doc_metadata_service import DocMetadataService
    from core.advanced_rag.knowlege_compile import structure
    from core.flow.extractor import extractor
    from core.flow.tokenizer import tokenizer
    from core.svr import knowledge_compilation, task_executor
    from core.utils.compilation_index import CompilationIndex

    env = ingest_api
    tenant, doc, kb = env["owners"][0], env["b"], env["kb"]
    group, tid, model = (uuid4().hex for _ in range(3))
    template = {"id": tid, "kind": "knowledge_graph", "name": "Planets", "config": {"kind": "knowledge_graph", "llm_id": model}}
    dsl = _compiler_flow()
    stale_id = "model:" + uuid4().hex
    dsl["components"]["Tokenizer:fixture"]["obj"]["params"]["setups"] = {"embedding_model": stale_id}
    dsl["components"]["Compiler:fixture"]["obj"]["params"]["compilation_template_group_id"] = group
    with Session(env["engine"]) as db:
        db.add(CompilationTemplateGroup(id=group, tenant_id=tenant, name=group, scope="file", templates=[template]))
        db.execute(sa.update(UserCanvas).where(UserCanvas.id == env["canvas"]).values(dsl=dsl))
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == kb).values(pipeline_id=env["canvas"]))
        db.execute(
            sa.update(Document)
            .where(Document.id == doc)
            .values(
                pipeline_id=None,
                parser_config={
                    "enable_metadata": True,
                    "metadata": [{"key": "planet", "type": "string"}, {"key": "rank", "type": "number"}, {"key": "valid", "type": "boolean"}],
                    "built_in_metadata": [{"key": "file_name"}],
                },
            )
        )
        dataset = db.get(Knowledgebase, kb)
        name, embedding_id = dataset.name, dataset.embd_id
        assert embedding_id and embedding_id != stale_id and dataset.tenant_embd_id is None
        db.commit()

    class Encoder:
        max_length = 512

        def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
            return np.array([([1.0, 0.0] if t == "b.txt" else [0.0, 1.0]) + [0.0] * 766 for t in texts]), len(texts)

    async def bundle(owner: str, kind: str, ref: str, **kwargs: Any) -> Any:
        assert owner == tenant
        if kind == "embedding":
            return Encoder()
        assert ref == model
        return SimpleNamespace(max_length=8192)

    async def metadata_chat(system: str, messages: Any) -> str:
        assert "planet" in system and "file_name" not in system
        return json.dumps({"planet": ["Mars，Earth", "Mars"], "rank": 0, "valid": False, "extra": "ignored"})

    metadata_model = SimpleNamespace(max_length=4096, async_chat=metadata_chat)
    monkeypatch.setattr(extractor.Extractor, "_load_chat_model", lambda *_: (metadata_model, None))
    selected = []

    def resolve(db: Session, owner: str, kind: str, ref: str) -> dict[str, Any]:
        selected.append((owner, kind, ref))
        return {}

    monkeypatch.setattr(tokenizer, "get_model_config_by_type_and_name", resolve)
    monkeypatch.setattr(tokenizer, "LLMBundle", lambda *args: Encoder())
    monkeypatch.setattr(knowledge_compilation, "build_named_bundle_async", bundle)
    monkeypatch.setattr(structure, "gen_json", AsyncMock(side_effect=[{"items": [{"name": "Mars", "type": "planet"}]}, {"items": []}]))
    assert post(env, [doc])["code"] == 0
    task_id = tasks(env, doc)[0]["id"]
    env["ingest_manifest"]["redis_keys"].extend([f"{env['canvas']}-{task_id}-logs", f"dataflow:{task_id}:checkpoint"])
    evidence(env, "manifest", env["ingest_manifest"])
    settings.docStoreConn.create_idx(env["collection"], kb, 768)
    with Session(env["engine"]) as db:
        task = TaskService.get_task(db, task_id)
        assert task is not None
        task.update(task_type="dataflow", dataflow_id=env["canvas"], file=None)
        asyncio.run(task_executor.run_dataflow(db, task))
    with Session(env["engine"]) as db:
        finished = db.get(Task, task_id)
        assert finished.progress == 1, finished.progress_msg
        stored = DocMetadataService.get_document_metadata(db, doc)
        assert stored and stored["planet"] == ["Mars", "Earth"] and stored["rank"] == 0 and stored["valid"] is False and stored["file_name"] == "b.txt"
        assert "extra" not in stored
        manifests = list(db.scalars(sa.select(CompilationRow.payload).where(CompilationRow.kb_id == kb)))
        assert manifests and all(m["compilation_template_ids"] == [tid] for m in manifests)
    rows = CompilationIndex(tenant, kb, name).read(manifests)
    (graph,) = [json.loads(row["content_with_weight"]) for row in rows if row["knowledge_graph_kwd"] == "graph"]
    (source_row,) = [row for row in index_snapshot(env) if row["available_int"] == 1]
    assert selected == [(tenant, "embedding", embedding_id)]
    assert graph["entities"][0]["source_chunk_ids"] == [source_row["pk"]]
    np.testing.assert_allclose(source_row["q_768_vec"], [0.1, 0.9] + [0.0] * 766)
    evidence(env, "compiler-source", {"task": task_id, "template": tid, "source": source_row["pk"]})


def test_pipeline_selection_checks_owner_kind_and_dataset_default(ingest_api: dict[str, Any]) -> None:
    from core.svr.task_executor import run_dataflow

    env = ingest_api
    doc, kb, flow = env["a"], env["kb"], env["canvas"]
    with Session(env["engine"]) as db:
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == kb).values(pipeline_id=flow))
        db.execute(sa.update(Document).where(Document.id == doc).values(pipeline_id=None))
        db.commit()
        for owner, kind in [(env["owners"][1], "dataflow_canvas"), (env["owners"][0], "agent_canvas")]:
            db.execute(sa.update(UserCanvas).where(UserCanvas.id == flow).values(user_id=owner, canvas_category=kind))
            db.commit()
            assert post(env, [doc])["code"] != 0
            assert not tasks(env, doc) and not REDIS_CONN.REDIS.xlen(env["queue"])
        db.execute(sa.update(UserCanvas).where(UserCanvas.id == flow).values(canvas_category="dataflow_canvas"))
        db.commit()
    assert post(env, [doc])["code"] == 0
    assert post(env, [doc])["code"] == 0
    (queued,) = tasks(env, doc)
    ((_, fields),) = REDIS_CONN.REDIS.xrange(env["queue"])
    message = json.loads(fields.get("message", fields.get(b"message")))
    assert message["dataflow_id"] == flow and message["task_type"] == "dataflow"
    with Session(env["engine"]) as db:
        task = TaskService.get_task(db, queued["id"])
        assert task is not None and task["pipeline_id"] == flow
        db.execute(sa.update(UserCanvas).where(UserCanvas.id == flow).values(dsl={"revision": 2}))
        db.commit()
        with pytest.raises(LookupError, match="definition changed"):
            asyncio.run(run_dataflow(db, {**task, **message}))
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == kb).values(pipeline_id=uuid4().hex))
        db.commit()
        changed = TaskService.get_task(db, queued["id"])
        assert changed is not None and changed["pipeline_id"] != flow
        with pytest.raises(LookupError, match="User pipeline not found"):
            asyncio.run(run_dataflow(db, {**changed, **message}))
    assert not index_snapshot(env)
    evidence(env, "pipeline-selection", {"flow": flow, "queued": queued["id"]})


@pytest.mark.parametrize("mode", ["resume", "changed", "cancel"])
def test_pipeline_checkpoint_is_scoped_and_progress_survives_restart(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    from common.exceptions import TaskCanceledException
    from core.flow.base import ProcessBase
    from core.flow.pipeline import Pipeline
    from tests.support.document_parser_update import definition

    env = ingest_api
    doc, flow, owner = env["a"], env["canvas"], env["owners"][0]
    dsl = definition()
    with Session(env["engine"]) as db:
        db.execute(sa.update(UserCanvas).where(UserCanvas.id == flow).values(dsl=dsl))
        db.execute(sa.update(Document).where(Document.id == doc).values(pipeline_id=flow))
        db.commit()
    assert post(env, [doc])["code"] == 0
    task_id = tasks(env, doc)[0]["id"]
    key, log, cancel = f"dataflow:{task_id}:checkpoint", f"{flow}-{task_id}-logs", f"{task_id}-cancel"
    env["ingest_manifest"]["redis_keys"].extend([key, log, cancel])
    evidence(env, "manifest", env["ingest_manifest"])

    class WorkerLost(BaseException):
        pass

    calls = []
    original = ProcessBase.invoke

    async def invoke(component: ProcessBase, **kwargs: Any) -> dict[str, Any]:
        if component._id == "Parser" and len(calls) == 1 and not restarted:
            raise WorkerLost()
        calls.append(component._id)
        if component._id == "File":
            return await original(component, **kwargs)
        assert kwargs["name"]
        component.set_output("name", kwargs["name"])
        component.callback(1, "Done")
        return component.output()

    monkeypatch.setattr(ProcessBase, "invoke", invoke)
    restarted = False
    with pytest.raises(WorkerLost):
        asyncio.run(Pipeline(dsl, owner, doc, task_id, flow, require_resume=True).run())
    assert 0 < REDIS_CONN.REDIS.ttl(key) <= 86400
    assert calls == ["File"]
    with Session(env["engine"]) as db:
        row = db.get(Document, doc)
        assert row and row.run == "1" and row.progress == pytest.approx(0.2) and "File" in row.progress_msg
        assert TaskService.get_task(db, task_id)
    assert tasks(env, doc)[0]["progress"] == pytest.approx(0.2)
    restarted = True
    if mode == "changed":
        dsl["revision"] = 2
    runner = Pipeline(dsl, owner, doc, task_id, flow, require_resume=True)
    if mode == "cancel":
        REDIS_CONN.REDIS.set(cancel, "1", ex=60)
        with pytest.raises(TaskCanceledException):
            asyncio.run(runner.run())
        assert calls == ["File"]
    else:
        assert asyncio.run(runner.run())["name"]
        assert calls == ["File"] * (2 if mode == "changed" else 1) + ["Parser", "TokenChunker", "Tokenizer"]
        traces = runner.fetch_logs()
        # The non-preview END signal carries no output or message.
        assert [step["component_id"] for step in traces] == ["File", "Parser", "TokenChunker", "Tokenizer"]
        assert [step["component_index"] for step in traces] == [0, 1, 2, 3]
        assert all(step["trace"][-1]["phase"] == "exit" for step in traces)
        with Session(env["engine"]) as db:
            row = db.get(Document, doc)
            assert row and row.run == "1" and row.progress == pytest.approx(0.8)
    assert not REDIS_CONN.REDIS.exists(key)
    evidence(env, "checkpoint-" + mode, {"calls": calls})


def test_document_delivery_claim_survives_commits_and_replays_unconfirmed_result(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from core.svr import task_executor as worker

    env = ingest_api
    assert post(env, [env["a"]])["code"] == 0
    task_id = tasks(env, env["a"])[0]["id"]
    monkeypatch.setattr(worker, "UNACKED_ITERATOR", None)
    monkeypatch.setattr(worker, "CONSUMER_NAME", env["queue"])
    monkeypatch.setattr(worker, "_MEMORY_RETRY_PENDING", False)
    monkeypatch.setattr(worker.settings, "get_svr_queue_names", lambda: [env["queue"]])
    queue, group = env["queue"], worker.SVR_CONSUMER_GROUP_NAME
    attempts = []

    async def process(db: Session, task: dict[str, Any]) -> None:
        attempts.append(task["id"])
        db.commit()
        with Session(env["engine"]) as concurrent, worker._DocumentClaim() as lease:
            monkeypatch.setattr(worker, "UNACKED_ITERATOR", None)
            assert await worker.collect(concurrent, claims=lease) == (None, None)
            assert lease.task_id is None
        assert REDIS_CONN.REDIS.xpending(queue, group)["pending"] == 1
        if len(attempts) > 1:
            TaskService.update_progress(db, task_id, {"progress": 1.0})

    monkeypatch.setattr(worker, "do_handle_task", process)
    with pytest.raises(RuntimeError, match="no durable result"):
        asyncio.run(worker.handle_task())
    assert REDIS_CONN.REDIS.xpending(queue, group)["pending"] == 1
    asyncio.run(worker.handle_task())
    assert attempts == [task_id, task_id]
    assert REDIS_CONN.REDIS.xpending(queue, group)["pending"] == 0
    with Session(env["engine"]) as db:
        assert db.get(Task, task_id).progress == 1


def _uploaded_graph(template: str) -> dict[str, Any]:
    from pathlib import Path

    # Saved custom graphs can still contain TagChunker after retiring the catalog entry.
    name = "qa" if template == "tag" else template
    raw = (Path(__file__).parents[2] / "agent/templates" / f"ingestion_pipeline_{name}.json").read_text()
    if template == "tag":
        raw = raw.replace("QAChunker", "TagChunker")
    return json.loads(raw)["dsl"]


@pytest.mark.parametrize(
    ("template", "payload", "expected"),
    [("one", "alpha beta", "alpha beta"), ("qa", "Q: sun\tA: star", "star"), ("tag", "alpha beta\tsolar", "alpha beta"), ("selected_pdf", "", "PAGE4"), ("mistral_pdf", "", "PAGE4")],
)
def test_builtin_pipeline_to_milvus(request: pytest.FixtureRequest, ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, template: str, payload: str, expected: str) -> None:

    import numpy as np

    from core.flow.tokenizer import tokenizer
    from core.svr import task_executor

    env = ingest_api
    tenant, doc, kb = env["owners"][0], env["b"], env["kb"]
    dsl = _uploaded_graph("one" if template in {"selected_pdf", "mistral_pdf"} else template)
    changes = {"pipeline_id": env["canvas"]}
    data = payload.encode()
    if template in {"selected_pdf", "mistral_pdf"}:
        from tests.pdf_bbox_support import make_pdf

        data = make_pdf(5)
        parser_id = next(k for k, node in dsl["components"].items() if node["obj"]["component_name"] == "Parser")
        changes.update(name="selected.pdf", parser_config={parser_id: {"pdf": {"suffix": ["pdf"], "output_format": "json", "parse_method": "plain_text", "pages": [[1, 2], [4, 4]]}}})
    selected: list[list[int]] = []
    if template == "mistral_pdf":
        from api.db.db_models import TenantModel, TenantModelInstance, TenantModelProvider
        from core.flow.chunker.builtin import PresentationChunker
        from core.flow.chunker.schema import TokenChunkerFromUpstream
        from deepdoc.parser.mistral_parser import MistralParser
        from tests.support.registered_model import register_model

        with Session(env["engine"]) as db:
            model = register_model(db, tenant_id=tenant, provider_name="Mistral OCR", model_name="mistral-ocr-latest", model_types=("ocr",), api_key="fixture-key")
            registered, instance, provider = model.id, model.instance_id, model.provider_id
            db.commit()

        def cleanup() -> None:
            with Session(env["engine"]) as db:
                db.execute(sa.delete(TenantModel).where(TenantModel.id == registered))
                db.execute(sa.delete(TenantModelInstance).where(TenantModelInstance.id == instance))
                db.execute(sa.delete(TenantModelProvider).where(TenantModelProvider.id == provider))
                db.commit()
            with Session(env["engine"]) as db:
                assert db.get(TenantModel, registered) is None

        request.addfinalizer(cleanup)
        changes["parser_config"][parser_id]["pdf"]["parse_method"] = registered
        for node in dsl["components"].values():
            if node["obj"]["component_name"] == "OneChunker":
                node["obj"]["component_name"] = "PresentationChunker"

        # Preserve the real page payload while simulating partial upstream chunks.
        # The embedding-only path must discard empty slots and number actual rows.
        split = PresentationChunker.split

        def sparse_pages(chunker: PresentationChunker, data: TokenChunkerFromUpstream) -> list[dict[str, Any]]:
            pages = split(chunker, data)
            assert len(pages) == 3
            return [{}, dict(pages[0], chunk_order_int=9), {"text": "  "}, pages[1], pages[2]]

        monkeypatch.setattr(PresentationChunker, "split", sparse_pages)
        for node in dsl["components"].values():
            if node["obj"]["component_name"] == "Tokenizer":
                node["obj"]["params"]["search_method"] = ["embedding"]

        def recognize(parser: MistralParser, method: str, path: str, action: str, **options: Any) -> dict[str, Any]:
            assert method == "POST" and path == "/ocr" and parser.api_key == "fixture-key"
            pages = options["json"]["pages"]
            selected.append(pages)
            return {
                "pages": [
                    {
                        "index": i,
                        "dimensions": {"width": 200, "height": 100},
                        "blocks": [{"type": "text", "content": f"PAGE{i + 1}", "top_left_x": 10, "top_left_y": 20, "bottom_right_x": 80, "bottom_right_y": 60}],
                    }
                    for i in pages
                ]
            }

        monkeypatch.setattr(MistralParser, "_request", recognize)
    with Session(env["engine"]) as db:
        db.execute(sa.update(UserCanvas).where(UserCanvas.id == env["canvas"]).values(dsl=dsl))
        db.execute(sa.update(Document).where(Document.id == doc).values(**changes))
        db.commit()
    env["storage_adapter"].put(kb, "b.txt", data)

    calls: list[list[str]] = []

    class Encoder:
        max_length = 512

        def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
            calls.append(texts)
            return np.array([[1.0] * 768 for _ in texts], dtype=np.float32), len(texts)

    def resolve(db: Session, owner: str, kind: str, ref: str) -> dict[str, Any]:
        assert owner == tenant and kind == "embedding"
        return {}

    monkeypatch.setattr(tokenizer, "get_model_config_by_type_and_name", resolve)
    monkeypatch.setattr(tokenizer, "LLMBundle", lambda *args: Encoder())
    assert post(env, [doc])["code"] == 0
    task_id = tasks(env, doc)[0]["id"]
    env["ingest_manifest"]["redis_keys"].extend([f"{env['canvas']}-{task_id}-logs", f"dataflow:{task_id}:checkpoint"])
    evidence(env, "manifest", env["ingest_manifest"])
    settings.docStoreConn.create_idx(env["collection"], kb, 768)
    monkeypatch.setattr(task_executor, "get_model_config_by_type_and_name", resolve)
    monkeypatch.setattr(task_executor, "LLMBundle", lambda *args, **kwargs: Encoder())
    monkeypatch.setattr(task_executor, "UNACKED_ITERATOR", None)
    monkeypatch.setattr(task_executor, "CONSUMER_NAME", env["queue"])
    monkeypatch.setattr(task_executor.settings, "get_svr_queue_names", lambda: [env["queue"]])
    ((_, fields),) = REDIS_CONN.REDIS.xrange(env["queue"])
    message = json.loads(fields.get("message", fields.get(b"message")))
    assert message["task_type"] == "dataflow" and message["dataflow_id"] == env["canvas"]
    asyncio.run(task_executor.handle_task())
    assert REDIS_CONN.REDIS.xpending(env["queue"], task_executor.SVR_CONSUMER_GROUP_NAME)["pending"] == 0
    with Session(env["engine"]) as db:
        finished = db.get(Task, task_id)
        assert finished.progress == 1, finished.progress_msg
    if template == "mistral_pdf":
        assert selected == [[0, 1, 3]]
        rows = sorted(index_snapshot(env), key=lambda row: row["content_with_weight"])
        assert [row["content_with_weight"] for row in rows] == ["PAGE1", "PAGE2", "PAGE4"]
        assert [row["page_num_int"] for row in rows] == [[1], [2], [4]]
        assert [row["chunk_order_int"] for row in rows] == [0, 1, 2]
        assert [text for batch in calls for text in batch if text.startswith("PAGE")] == ["PAGE1", "PAGE2", "PAGE4"]
        assert all(text.strip() for batch in calls for text in batch)
        for row in rows:
            assert "_pdf_positions" not in row and "positions" not in row
            np.testing.assert_allclose(row["q_768_vec"], [1.0] * 768)
        return
    (row,) = index_snapshot(env)
    assert expected in row["content_with_weight"]
    if template == "selected_pdf":
        text = row["content_with_weight"]
        assert [i for i in range(1, 6) if f"PAGE{i}" in text] == [1, 2, 4]
    np.testing.assert_allclose(row["q_768_vec"], [1.0] * 768)


@pytest.mark.parametrize("fault", ["blank", "null", "non_string", "negative_usage", "provider_usage", "partial_batch"])
def test_invalid_pipeline_output_has_no_index_or_counter_side_effects(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    import numpy as np

    from core.flow.pipeline import Pipeline
    from core.svr import task_executor as worker

    env = ingest_api
    doc_id = env["b"]
    with Session(env["engine"]) as db:
        db.execute(sa.update(Document).where(Document.id == doc_id).values(pipeline_id=env["canvas"]))
        db.commit()
    assert post(env, [doc_id])["code"] == 0
    task_id = tasks(env, doc_id)[0]["id"]
    calls: list[list[str]] = []

    class Encoder:
        max_length = 128

        def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
            calls.append(texts)
            return np.ones((1 if fault == "partial_batch" else len(texts), 768)), -1 if fault == "provider_usage" else 2

    async def output(*args: Any, **kwargs: Any) -> dict[str, Any]:
        bad_text = {"blank": "   ", "null": None, "non_string": ["text"]}.get(fault, "second")
        return {"chunks": [{"text": "first"}, {"text": bad_text}], "embedding_token_consumption": -1 if fault == "negative_usage" else 0}

    monkeypatch.setattr(Pipeline, "run", output)
    monkeypatch.setattr(worker.settings, "EMBEDDING_BATCH_SIZE", 2)
    settings.docStoreConn.create_idx(env["collection"], env["kb"], 768)
    with Session(env["engine"]) as db:
        task = TaskService.get_task(db, task_id)
        assert task is not None
        task.update(task_type="dataflow", dataflow_id=env["canvas"], file=None)
        asyncio.run(worker.run_dataflow(db, task, encoder=Encoder(), expected_dim=768))
    assert calls == ([["first", "second"]] if fault in {"provider_usage", "partial_batch"} else [])
    assert index_snapshot(env) == []
    with Session(env["engine"]) as db:
        doc, kb, failed = db.get(Document, doc_id), db.get(Knowledgebase, env["kb"]), db.get(Task, task_id)
        assert doc and kb and failed
        assert failed.progress == -1
        assert (doc.chunk_num, doc.token_num, kb.chunk_num, kb.token_num) == (0, 0, 0, 0)
    evidence(env, "invalid-pipeline-output", {"fault": fault, "calls": calls, "task": task_id, "stored": 0})


@pytest.mark.parametrize(
    ("template", "payload"),
    [
        ("general", "fietsen huizen"),
        ("qa", 'fietsen huizen,"first, answer\nsecond ""line"""\nwindmolens,blades'),
        ("tag", 'prefix\n"fietsen huizen,\nbruggen","RAG,ops.example"\nwindmolens,blades'),
    ],
)
def test_uploaded_dutch_pipeline_preserves_terms_and_tags(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, template: str, payload: str) -> None:
    """Upload through REST, execute the bound graph, and inspect physical Milvus fields with a fresh client."""

    import requests

    from api.db.db_models import File
    from api.db.services.document_ingest_recovery import recovery_key
    from core.flow.tokenizer.tokenizer import Tokenizer
    from core.nlp import rag_tokenizer
    from core.svr import task_executor

    env = ingest_api
    tenant, kb, flow = env["owners"][0], env["kb"], env["canvas"]
    filename = "fietsen huizen.txt"
    dsl = _uploaded_graph(template)
    config: dict[str, Any] = {}
    manifest = env["ingest_manifest"]
    manifest["objects"].append(f"{kb}/{filename}")
    evidence(env, "manifest", manifest)
    with Session(env["engine"]) as db:
        if template == "general":
            extractor = next(name for name in dsl["components"] if name.startswith("Extractor:"))
            folder, source_id = uuid4().hex, uuid4().hex
            manifest["file_ids"].extend([folder, source_id])
            manifest["objects"].append(f"{folder}/examples.csv")
            evidence(env, "manifest", manifest)
            examples = b'fietsen huizen,"RAG,ops.example"'
            db.add(File(id=folder, parent_id=folder, tenant_id=tenant, created_by=tenant, name="Examples", type="folder"))
            db.add(File(id=source_id, parent_id=folder, tenant_id=tenant, created_by=tenant, name="examples.csv", location="examples.csv", size=len(examples), type="doc"))
            env["storage_adapter"].put(folder, "examples.csv", examples)
            config[extractor] = {"auto_tags": 2, "tag_file_id": source_id}
        db.execute(sa.update(UserCanvas).where(UserCanvas.id == flow).values(dsl=dsl))
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == kb).values(language="Dutch", pipeline_id=flow, parser_config=config))
        db.commit()

    headers = {"Authorization": "Bearer " + env["jwt"]}
    url = env["base"] + f"/api/v1/datasets/{kb}/documents"
    response = requests.post(url, headers=headers, params={"type": "local"}, files={"file": (filename, payload.encode())}, timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0, response.text
    [document] = response.json()["data"]
    doc_id = document["id"]
    manifest["document_ids"].append(doc_id)
    manifest["redis_keys"].append(recovery_key(doc_id))
    evidence(env, "manifest", manifest)
    assert document["pipeline_id"] == flow and document["parser_config"] == config
    assert env["storage_adapter"].get_bytes(kb, filename) == payload.encode()

    async def embedding(tokenizer: Tokenizer, name: str, chunks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
        assert name == filename
        for chunk in chunks:
            chunk["q_768_vec"] = [1.0] * 768
        return chunks, len(chunks)

    monkeypatch.setattr(Tokenizer, "_embedding", embedding)
    settings.docStoreConn.create_idx(env["collection"], kb, 768)
    started = requests.post(url + "/parse", headers=headers, json={"document_ids": [doc_id]}, timeout=30)
    assert started.status_code == 200 and started.json()["code"] == 0, started.text
    task_id = tasks(env, doc_id)[0]["id"]
    manifest["redis_keys"].extend([f"{flow}-{task_id}-logs", f"dataflow:{task_id}:checkpoint"])
    evidence(env, "manifest", manifest)
    with Session(env["engine"]) as db:
        task = TaskService.get_task(db, task_id)
        assert task is not None and task["language"] == "Dutch" and task["parser_config"] == config
        task.update(task_type="dataflow", dataflow_id=flow, file=None)
        asyncio.run(task_executor.run_dataflow(db, task))

    rows = index_snapshot(env)
    assert tasks(env, doc_id)[0]["progress"] == 1
    assert len(rows) == (1 if template == "general" else 2)
    with Session(env["engine"]) as db:
        assert db.get(Document, doc_id).chunk_num == len(rows)
        assert db.get(UserCanvas, flow).dsl == dsl
        log = db.scalar(sa.select(PipelineOperationLog).where(PipelineOperationLog.document_id == doc_id))
        assert log is not None
        if template == "general":
            effective = log.dsl["components"][extractor]["obj"]["params"]
            assert {key: effective[key] for key in config[extractor]} == config[extractor]
    title = "fietsen huizen"
    tokenizer = rag_tokenizer.for_language("Dutch")
    terms = tokenizer.tokenize(title)
    assert terms != rag_tokenizer.tokenize(title)
    assert all(row["title_tks"] == terms and row["q_768_vec"] == [1.0] * 768 for row in rows)
    [match] = (row for row in rows if title in row["content_with_weight"])
    content = "prefix\nfietsen huizen,\nbruggen" if template == "tag" else title
    assert match["content_ltks"] == tokenizer.tokenize(content)
    assert match["content_sm_ltks"] == tokenizer.fine_grained_tokenize(match["content_ltks"])
    if template == "qa":
        assert 'first, answer\nsecond "line"' in match["content_with_weight"]
    elif template == "tag":
        assert match["content_with_weight"] == content
        assert json.loads(match["tag_kwd"]) == ["RAG", "ops_example"]
    else:
        assert json.loads(match["tag_feas"]) == {"RAG": 1, "ops_example": 1}


@pytest.mark.parametrize(
    ("delimiter", "expected"),
    [
        pytest.param("。*`@@`", ["第一条。", "第二条*", "第三条", "第四条."], id="custom"),
        pytest.param("。*@", ["第一条。", "第二条*", "第三条@@", "第四条."], id="bare"),
        pytest.param("", [], id="disabled"),
    ],
)
def test_builtin_child_parameters_reach_index(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, delimiter: str, expected: list[str]) -> None:
    import numpy as np

    from api.utils.api_utils import get_parser_config
    from core.svr import task_executor as worker

    env, doc_id = ingest_api, ingest_api["b"]
    text = "第一条。第二条*第三条@@第四条."
    enabled = bool(delimiter)
    config = get_parser_config("naive", {"enable_children": enabled, "children_delimiter": delimiter, "enable_metadata": False})
    env["storage_adapter"].put(env["kb"], "b.txt", text.encode())
    with Session(env["engine"]) as db:
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == env["kb"]).values(parser_config=config))
        db.execute(sa.update(Document).where(Document.id == doc_id).values(parser_config=config))
        db.commit()

    class Encoder:
        max_length = 512

        def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
            return np.ones((len(texts), 768), dtype=np.float32), len(texts)

    monkeypatch.setattr(worker, "get_model_config_by_type_and_name", lambda *args: {})
    monkeypatch.setattr(worker, "LLMBundle", lambda *args, **kwargs: Encoder())
    settings.docStoreConn.create_idx(env["collection"], env["kb"], 768)
    assert post(env, [doc_id])["code"] == 0
    task_id = tasks(env, doc_id)[0]["id"]
    with Session(env["engine"]) as db:
        task = TaskService.get_task(db, task_id)
        assert task is not None
        assert task["parser_config"]["enable_children"] is enabled
        assert task["parser_config"]["children_delimiter"] == delimiter
        task["task_type"] = ""
        asyncio.run(worker.do_handle_task(db, task))
    rows = index_snapshot(env)
    assert {row["doc_id"] for row in rows} == {doc_id}
    children = sorted((row for row in rows if row["available_int"] == 1), key=lambda row: row["chunk_order_int"])
    parents = [row for row in rows if row["available_int"] == 0]
    assert len(rows) == (5 if enabled else 1)
    assert [row["content_with_weight"].strip() for row in children] == (expected if enabled else [text])
    assert [row["content_with_weight"].strip() for row in parents] == ([text] if enabled else [])
    if enabled:
        assert {row["mom_id"] for row in children} == {parents[0]["pk"]}
    else:
        assert not children[0].get("mom_id")
    assert tasks(env, doc_id)[0]["progress"] == 1
    evidence(env, "child-readback", {"enabled": enabled, "rows": [{k: row.get(k) for k in ("pk", "mom_id", "content_with_weight", "available_int")} for row in rows]})


def test_worker_checkpoint_identifies_masked_canvas_edit(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.utils.document_parser_mode import document_pipeline_digest
    from core.flow.base import ProcessBase
    from core.flow.pipeline import document_pipeline_dsl
    from core.svr.task_executor import run_dataflow
    from tests.support.document_parser_update import definition

    env = ingest_api
    doc, flow = env["a"], env["canvas"]
    dsl = definition()
    params = dsl["components"]["Parser"]["obj"]["params"]
    params["text&code"] = params.pop("setups")["text&code"]
    config = {"Parser": {"text&code": {"suffix": ["txt"], "output_format": "text"}}}
    original_dsl = document_pipeline_dsl(dsl, config, None)
    with env["engine"].begin() as db:
        db.execute(sa.update(UserCanvas).where(UserCanvas.id == flow).values(dsl=dsl))
        db.execute(sa.update(Document).where(Document.id == doc).values(pipeline_id=flow, parser_config=config))
    assert post(env, [doc])["code"] == 0
    task_id = tasks(env, doc)[0]["id"]
    key = f"dataflow:{task_id}:checkpoint"
    env["ingest_manifest"]["redis_keys"].extend([key, f"{flow}-{task_id}-logs"])
    evidence(env, "manifest", env["ingest_manifest"])

    class WorkerLost(BaseException):
        pass

    calls: list[str] = []
    original = ProcessBase.invoke

    async def interrupt(component: ProcessBase, **kwargs: Any) -> dict[str, Any]:
        calls.append(component._id)
        if component._id == "Parser":
            raise WorkerLost()
        return await original(component, **kwargs)

    monkeypatch.setattr(ProcessBase, "invoke", interrupt)
    for i in range(3):
        with Session(env["engine"]) as db:
            if i == 2:
                params["text&code"]["suffix"] = ["log"]
                assert document_pipeline_dsl(dsl, config, None) == original_dsl
                digest = document_pipeline_digest(flow, dsl, config, db.get_one(Document, doc).name)
                db.execute(sa.update(UserCanvas).where(UserCanvas.id == flow).values(dsl=dsl))
                db.execute(sa.update(Task).where(Task.id == task_id).values(digest=digest))
                db.commit()
            task = TaskService.get_task(db, task_id)
            assert task
            with pytest.raises(WorkerLost):
                asyncio.run(run_dataflow(db, {**task, "dataflow_id": flow, "task_type": "dataflow"}))
        assert 0 < REDIS_CONN.REDIS.ttl(key) <= 86400
    assert calls == ["File", "Parser", "Parser", "File", "Parser"]
    assert not index_snapshot(env)
