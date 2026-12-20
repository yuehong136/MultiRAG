"""Document ingestion and real Milvus vector readback across classic and dataflow workers."""

import asyncio
import json
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import Document, Knowledgebase, PipelineOperationLog, Task
from api.db.services.task_service import TaskService
from common import settings
from tests.integration.test_document_ingest import evidence, index_snapshot, post, source, tasks
from tests.integration.test_document_ingest import ingest_api as ingest_api
from tests.support.document_parse_retirement import parse_api as parse_api
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api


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
        return {"chunks": [{"text": "already encoded", "q_768_vec": existing}, {"text": "encode this", "metadata": {"category": "mixed"}}], "embedding_token_consumption": 4}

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
        "Compiler:fixture": {"compilation_template_group_ids": ["fixture-group"], "llm_id": "a" * 32},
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
    from core.advanced_rag.knowlege_compile import structure
    from core.flow.tokenizer import tokenizer
    from core.svr import knowledge_compilation, task_executor
    from core.utils.compilation_index import CompilationIndex

    env = ingest_api
    tenant, doc, kb = env["owners"][0], env["b"], env["kb"]
    group, tid, model = (uuid4().hex for _ in range(3))
    template = {"id": tid, "kind": "knowledge_graph", "name": "Planets", "config": {"kind": "knowledge_graph", "llm_id": model}}
    dsl = _compiler_flow()
    dsl["components"]["Compiler:fixture"]["obj"]["params"]["compilation_template_group_ids"] = [group]
    with Session(env["engine"]) as db:
        db.add(CompilationTemplateGroup(id=group, tenant_id=tenant, name=group, scope="file", templates=[template]))
        db.execute(sa.update(UserCanvas).where(UserCanvas.id == env["canvas"]).values(dsl=dsl))
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == kb).values(pipeline_id=env["canvas"]))
        db.execute(sa.update(Document).where(Document.id == doc).values(pipeline_id=None))
        name = db.get(Knowledgebase, kb).name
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

    monkeypatch.setattr(tokenizer, "get_model_config_by_type_and_name", lambda *args: {})
    monkeypatch.setattr(tokenizer, "LLMBundle", lambda *args: Encoder())
    monkeypatch.setattr(knowledge_compilation, "build_named_bundle_async", bundle)
    monkeypatch.setattr(structure, "gen_json", AsyncMock(side_effect=[{"items": [{"name": "Mars", "type": "planet"}]}, {"items": []}]))
    assert post(env, [doc])["code"] == 0
    task_id = tasks(env, doc)[0]["id"]
    env["ingest_manifest"]["redis_keys"].append(f"{env['canvas']}-{task_id}-logs")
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
        manifests = list(db.scalars(sa.select(CompilationRow.payload).where(CompilationRow.kb_id == kb)))
        assert manifests and all(m["compilation_template_ids"] == [tid] for m in manifests)
    rows = CompilationIndex(tenant, kb, name).read(manifests)
    (graph,) = [json.loads(row["content_with_weight"]) for row in rows if row["knowledge_graph_kwd"] == "graph"]
    (source_row,) = [row for row in index_snapshot(env) if row["available_int"] == 1]
    assert graph["entities"][0]["source_chunk_ids"] == [source_row["pk"]]
    np.testing.assert_allclose(source_row["q_768_vec"], [0.1, 0.9] + [0.0] * 766)
    evidence(env, "compiler-source", {"task": task_id, "template": tid, "source": source_row["pk"]})
