"""Retired rerun, historical projection and new logs from the worker's real parser."""

import asyncio
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import numpy as np
import pytest
import sqlalchemy as sa
import uvicorn  # noqa: F401 -- load before Canvas patches asyncio
from sqlalchemy.orm import Session

from api.apps import app
from api.db.db_models import Document, Knowledgebase, PipelineOperationLog, Task, UserCanvas
from api.db.services import document_task_service, task_service
from common import settings
from common.constants import TaskStatus
from core.flow.pipeline import Pipeline
from core.svr import task_executor
from core.utils.redis_conn import REDIS_CONN
from tests.support.agent_update_release import release_api as release_api
from tests.support.pipeline_dataflow import pipeline_api as pipeline_api
from tests.support.pipeline_dataflow import pipeline_dsl


@pytest.fixture
def logs_api(pipeline_api: dict[str, Any]) -> Iterator[dict[str, Any]]:
    env = pipeline_api
    owner, foreign = env["owners"][:2]
    kb, other, doc, old, empty, outside, crossed, dataset, mixed = [uuid4().hex for _ in range(9)]
    env["journal"].event("reserve-ingestion", datasets=[kb, other], doc=doc, logs=[old, empty, outside, crossed, dataset, mixed])
    legacy = pipeline_dsl()
    legacy["components"]["File"]["obj"]["params"]["outputs"] = {"name": {"value": "old.txt"}, "file": {"value": {"id": "PRIVATE"}}}
    legacy["components"]["Parser:initial"]["obj"]["params"].update(outputs={"text": {"value": "PRIVATE"}}, custom_header="PRIVATE", debug_inputs={"blob": "PRIVATE"})
    legacy["graph"]["nodes"][1]["data"]["form"]["outputs"] = {"json": {"value": [{"text": "PRIVATE"}]}}
    legacy.update(path=["File"], history=["PRIVATE"], globals={"sys.files": ["PRIVATE"]}, variables={"mode": "plain", "auth": {"type": "person_data", "value": "PRIVATE"}, "q_1024_vec": [0.3, 0.1]})
    with Session(env["engine"]) as writer:
        for dataset_id, user in [(kb, owner), (other, foreign)]:
            writer.add(Knowledgebase(id=dataset_id, tenant_id=user, created_by=user, name="Ingestion", embd_id="", permission="me", doc_num=1))
        writer.add(Document(id=doc, kb_id=kb, created_by=owner, parser_id="naive", pipeline_id=env["flow_id"], type="doc", name="input.txt", location="input.txt", run=TaskStatus.DONE))
        for key, dataset_id, tenant in [(old, kb, owner), (empty, kb, owner), (outside, other, foreign), (crossed, kb, foreign), (dataset, kb, owner), (mixed, kb, foreign)]:
            writer.add(
                PipelineOperationLog(
                    id=key,
                    kb_id=dataset_id,
                    tenant_id=tenant,
                    document_id=task_service.GRAPH_RAPTOR_FAKE_DOC_ID if key in {mixed, dataset} else doc,
                    pipeline_id=env["flow_id"],
                    pipeline_title="Preview",
                    document_name="input.txt",
                    parser_id="naive",
                    document_type="doc",
                    document_suffix="txt",
                    source_from="local",
                    progress=1,
                    operation_status=TaskStatus.DONE,
                    dsl=legacy,
                )
            )
        writer.flush()
        writer.execute(sa.update(PipelineOperationLog).where(PipelineOperationLog.id == empty).values(dsl=sa.null()))
        writer.commit()
    env.update(kb=kb, other=other, doc=doc, old=old, empty=empty, outside=outside, crossed=crossed, dataset=dataset, mixed=mixed, legacy=legacy)
    try:
        yield env
    finally:
        with Session(env["engine"]) as writer:
            writer.execute(sa.delete(PipelineOperationLog).where(PipelineOperationLog.kb_id.in_([kb, other])))
            writer.execute(sa.delete(Task).where(Task.doc_id == doc))
            writer.execute(sa.delete(Document).where(Document.id == doc))
            writer.execute(sa.delete(Knowledgebase).where(Knowledgebase.id.in_([kb, other])))
            writer.commit()
        with Session(env["engine"]) as reader:
            assert not reader.scalar(sa.select(PipelineOperationLog.id).where(PipelineOperationLog.kb_id.in_([kb, other])))
            assert not reader.scalar(sa.select(Task.id).where(Task.doc_id == doc))
            assert not reader.get(Document, doc) and not reader.get(Knowledgebase, kb) and not reader.get(Knowledgebase, other)
        env["journal"].event("ingestion-cleanup", absent=True)


def test_history_authorization_and_retired_rerun(logs_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = logs_api
    kb, old = env["kb"], env["old"]
    base, client = env["base"], env["client"]
    peer = {"Authorization": "Bearer " + env["foreign_jwt"]}
    rest = f"{base}/api/v1/datasets/{kb}/ingestions"
    legacy = f"{base}/v1/kb"
    trace_key = env["queue"]

    def state() -> list[Any]:
        with Session(env["engine"]) as reader:
            return [[dict(row) for row in reader.execute(sa.select(model.__table__).order_by(model.id)).mappings()] for model in (Knowledgebase, PipelineOperationLog, Task, UserCanvas, Document)] + [
                REDIS_CONN.REDIS.dump(trace_key)
            ]

    before = state()
    schema = app.openapi()
    assert "/api/v1/agents/rerun" not in schema["paths"] and "RerunRequest" not in schema["components"]["schemas"]
    assert "get" in schema["paths"]["/api/v1/agents/{canvas_id}"]
    with monkeypatch.context() as guards:
        guards.setattr(settings.docStoreConn, "delete", lambda *a, **kw: pytest.fail("unexpected index write"))
        guards.setattr(REDIS_CONN, "queue_product", lambda *a, **kw: pytest.fail("unexpected publish"))
        for headers in [{}, peer]:
            for path in ["/api/v1/agents/rerun", "/v1/canvas/rerun"]:
                result = client.post(base + path, json={"id": old, "component_id": "File", "dsl": pipeline_dsl()}, headers=headers, timeout=30)
                assert result.status_code == 404, (path, result.status_code)
    assert state() == before
    for url, field in [(rest + "/" + old, "code"), (legacy + "/pipeline_log_detail?log_id=" + old, "retcode")]:
        for headers in [{}, {"Authorization": "Bearer " + env["keys"][0]}] if field == "code" else [{}]:
            response = client.get(url, headers=headers, timeout=30).json()
            assert response[field] == 0 and "PRIVATE" not in json.dumps(response)
            record = response["data"]
            dsl = record["dsl"]
            assert dsl["components"] == pipeline_dsl()["components"] and dsl["graph"] == pipeline_dsl()["graph"]
            assert dsl["path"] == ["File"] and dsl["variables"] == {"mode": "plain", "auth": {"type": "person_data", "value": "[PERSON_DATA_DECRYPTED]"}}
            assert record["document_id"] == env["doc"]
        assert client.get(url, headers=peer, timeout=30).json()[field] != 0
        assert client.get(url, headers={"Authorization": ""}, timeout=30).status_code == 401
        assert client.get(url.replace(old, env["empty"]), timeout=30).json()["data"]["dsl"] == {}
        for invalid in [env["crossed"], env["outside"]]:
            assert client.get(url.replace(old, invalid), timeout=30).json()[field] != 0
    for kind, suffix, expected in [("file", "list_pipeline_logs", {old, env["empty"]}), ("dataset", "list_pipeline_dataset_logs", {env["dataset"]})]:
        for method, url, code in [("GET", rest + "?log_type=" + kind, "code"), ("POST", f"{legacy}/{suffix}?kb_id={kb}", "retcode")]:
            result = client.request(method, url, json={} if method == "POST" else None, timeout=30).json()
            assert result[code] == 0 and "PRIVATE" not in json.dumps(result)
            assert result["data"]["total"] == len(expected) and {item["id"] for item in result["data"]["logs"]} == expected
            assert client.request(method, url, json={} if method == "POST" else None, headers=peer, timeout=30).json()[code] != 0
    delete = legacy + "/delete_pipeline_logs?kb_id=" + kb
    for ids, headers in [([old], peer), ([old, env["outside"]], {}), ([env["crossed"]], {}), ([], {})]:
        assert client.post(delete, json={"log_ids": ids}, headers=headers, timeout=30).json()["retcode"] != 0
        assert state() == before
    assert client.post(delete, json={"log_ids": [env["empty"]]}, timeout=30).json()["retcode"] == 0
    with Session(env["engine"]) as reader:
        assert reader.get(PipelineOperationLog, env["empty"]) is None
        assert reader.get(PipelineOperationLog, old).dsl == env["legacy"]
        assert reader.get(PipelineOperationLog, env["outside"]) is not None
    print("404 x 4, no queue/index/SQL delta, authorized REST & kb history filtered, mixed delete rolled back")


@pytest.mark.parametrize("case", ["normal", "text", "inflight", "failure", "punctuation", "empty", "blank", "parser_failure"])
def test_worker_writes_only_pipeline_definition(logs_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    env = logs_api
    task_id, doc, kb, owner = uuid4().hex, env["doc"], env["kb"], env["owners"][0]
    env["journal"].event("reserve-worker", task=task_id, doc=doc, dataset=kb, case=case)
    # TXT preserves punctuation. Only a subsequent explicit delimiter can
    # remove it. Whitespace alone is rejected before the parser emits output.
    payload = {"empty": b"!!", "punctuation": b"!!", "blank": b"\n"}.get(case, b"PRIVATE-binary-content")
    expected = pipeline_dsl()
    path = ["File", "Parser:initial"]
    if case == "empty":
        split = "TokenChunker:empty"
        params = {"delimiter_mode": "delimiter", "delimiters": ["`!!`"]}
        path.append(split)
        expected["components"]["Parser:initial"]["downstream"] = [split]
        expected["components"][split] = {"obj": {"component_name": "TokenChunker", "params": params}, "upstream": ["Parser:initial"], "downstream": []}
        expected["graph"]["nodes"].append({"id": split, "type": "ragNode", "data": {"label": "TokenChunker", "name": "Split", "form": params}, "position": {"x": 700, "y": 50}})
        expected["graph"]["edges"].append({"id": "split", "source": "Parser:initial", "sourceHandle": "start", "target": split, "targetHandle": "end"})
        with Session(env["engine"]) as writer:
            writer.get(UserCanvas, env["flow_id"]).dsl = expected
            writer.commit()
    if case == "text":
        expected["components"]["Parser:initial"]["obj"]["params"]["setups"]["text&code"]["output_format"] = "text"
        expected["graph"]["nodes"][1]["data"]["form"]["setups"][0]["output_format"] = "text"
        source = pipeline_dsl()
        source["components"]["Parser:initial"]["obj"]["params"].update(setups=expected["components"]["Parser:initial"]["obj"]["params"]["setups"], outputs={"json": {"value": []}})
        source["graph"] = expected["graph"]
        source["variables"] = {"features": [{"q_768_vec": [0.5], "q_768_vector": 7}]}
        with Session(env["engine"]) as writer:
            writer.get(UserCanvas, env["flow_id"]).dsl = source
            writer.commit()
    if case == "parser_failure":
        with Session(env["engine"]) as writer:
            writer.get(Document, doc).name = "input.unsupported"
            writer.commit()
    assert settings.STORAGE_IMPL.put(kb, "input.txt", payload)
    if case == "inflight":
        assert settings.STORAGE_IMPL.put(kb, "old.txt", payload)
    indexed: list[dict[str, Any]] = []

    class Embedding:
        max_length = 500

        def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
            assert texts == [payload.decode()]
            if case == "failure":
                raise ValueError("Controlled embedding failure: " + payload.decode())
            return np.array([[0.2, 0.3]]), 7

    async def index(_db: Session, tid: str, tenant: str, dataset: str, chunks: list[dict[str, Any]], *args: Any) -> bool:
        assert (tid, tenant, dataset) == (task_id, owner, kb)
        indexed.extend(chunks)
        return True

    monkeypatch.setattr(task_executor, "get_tenant_default_model_by_type", lambda *args: {})
    monkeypatch.setattr(task_executor, "LLMBundle", lambda *args: Embedding())
    monkeypatch.setattr(task_executor, "get_schema", AsyncMock(return_value={}))
    monkeypatch.setattr(task_executor, "insert_chunks", index)
    monkeypatch.setattr(document_task_service, "document_history", lambda *args: indexed)
    with Session(env["engine"]) as db:
        if case == "inflight":
            db.add(Task(id=task_id, doc_id=doc, task_type="dataflow_rerun"))
            db.get(Document, doc).run = TaskStatus.RUNNING.value
            db.commit()
            message = {"id": task_id, "task_type": "dataflow_rerun", "dataflow_id": env["old"], "doc_id": doc, "tenant_id": owner, "kb_id": kb}
            assert REDIS_CONN.queue_product(env["queue"], message)
        else:
            assert task_service.queue_dataflow(db, owner, env["flow_id"], task_id, doc) == (True, "")
        receipt, task = asyncio.run(task_executor.collect(db))
        assert task["id"] == task_id
        asyncio.run(task_executor.run_dataflow(db, task))
        assert receipt.ack()
    with Session(env["engine"]) as reader:
        row = reader.scalars(
            sa.select(PipelineOperationLog).where(PipelineOperationLog.kb_id == kb, PipelineOperationLog.id.not_in([env[x] for x in ("old", "empty", "dataset", "crossed", "mixed")]))
        ).one()
        assert reader.get(PipelineOperationLog, env["old"]).dsl == env["legacy"]
        assert "PRIVATE" not in json.dumps(row.dsl) and "outputs" not in json.dumps(row.dsl)
        if case == "text":
            assert row.dsl["variables"] == {"features": [{"q_768_vector": 7}]}
            assert reader.get(UserCanvas, env["flow_id"]).dsl["variables"] == source["variables"]
        assert row.dsl["components"] == expected["components"] and row.dsl["graph"] == expected["graph"]
        assert row.dsl["path"] == path and row.dsl["task_id"] == task_id
        assert Pipeline(row.dsl).get_component_obj("Parser:initial").component_name == "Parser"
        assert "PRIVATE" not in row.progress_msg
        failed = case in {"failure", "parser_failure", "blank"}
        assert row.progress == reader.get(Task, task_id).progress == (-1 if failed else 1)
        assert row.operation_status == (TaskStatus.FAIL if failed else TaskStatus.DONE)
        assert reader.get(Document, doc).chunk_num == len(indexed) == (0 if failed or case == "empty" else 1)
        if indexed:
            assert indexed[0]["content_with_weight"] == payload.decode()
        result = env["client"].get(f"{env['base']}/api/v1/datasets/{kb}/ingestions/{row.id}", timeout=30).json()
        assert result["code"] == 0 and result["data"]["dsl"] == row.dsl
        print("operation log SQL and GET", case, row.operation_status, row.progress, "chunks", len(indexed), "static definition reload OK")


@pytest.mark.parametrize("key", ["outside", "crossed", "dataset"])
def test_worker_rejects_history_from_another_scope(logs_api: dict[str, Any], key: str) -> None:
    env = logs_api
    task = {"id": uuid4().hex, "task_type": "dataflow_rerun", "dataflow_id": env[key], "doc_id": env["doc"], "tenant_id": env["owners"][0], "kb_id": env["kb"]}
    with Session(env["engine"]) as db, pytest.raises(LookupError, match="Pipeline log not found"):
        asyncio.run(task_executor.run_dataflow(db, task))
    with Session(env["engine"]) as db:
        assert db.get(Document, env["doc"]).chunk_num == 0
        assert db.get(PipelineOperationLog, env[key]).dsl == env["legacy"]


def test_multi_task_log_waits_for_document_completion(logs_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = logs_api
    kb, doc = env["kb"], env["doc"]
    first, last = uuid4().hex, uuid4().hex
    env["journal"].event("reserve-worker", tasks=[first, last], doc=doc, dataset=kb, case="terminal log")
    with Session(env["engine"]) as db:
        db.add_all([Task(id=first, doc_id=doc, progress=1, progress_msg="first"), Task(id=last, doc_id=doc, progress=0.25, progress_msg="last")])
        db.execute(sa.update(Document).where(Document.id == doc).values(run=TaskStatus.RUNNING, progress=0.5))
        db.commit()

    def record(task_id: str) -> None:
        document_task_service.record_task_pipeline(env["engine"], task_id, doc, kb, env["flow_id"], '{"components": {}, "history": ["PRIVATE"]}')

    def read() -> tuple[str, float, int]:
        with Session(env["engine"]) as reader:
            row = reader.get(Document, doc)
            count = reader.scalar(sa.select(sa.func.count()).select_from(PipelineOperationLog).where(PipelineOperationLog.document_id == doc))
            return row.run, row.progress, count

    before = read()
    with monkeypatch.context() as guards:

        def fail_refresh(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("failed task refresh")

        guards.setattr(task_service.TaskService, "query", fail_refresh)
        with pytest.raises(RuntimeError, match="failed task refresh"):
            record(first)
    assert read() == before
    record(first)
    assert read() == (TaskStatus.RUNNING, 0.625, before[2])

    with env["engine"].begin() as db:
        db.execute(sa.update(Task).where(Task.id == last).values(progress=1))
    # Force a real PostgreSQL length violation after the document refresh.
    with monkeypatch.context() as guards:
        guards.setattr("api.db.services.pipeline_operation_log_service.get_uuid", lambda: "x" * 33)
        with pytest.raises(sa.exc.DataError):
            record(last)
    assert read() == (TaskStatus.RUNNING, 0.625, before[2])
    record(last)
    assert read() == (TaskStatus.DONE, 1, before[2] + 1)
    with Session(env["engine"]) as reader:
        row = reader.scalars(
            sa.select(PipelineOperationLog).where(PipelineOperationLog.document_id == doc, PipelineOperationLog.id.not_in([env["old"], env["empty"], env["crossed"], env["outside"]]))
        ).one()
        assert (row.kb_id, row.tenant_id, row.operation_status, row.progress, row.dsl) == (kb, env["owners"][0], TaskStatus.DONE, 1, {"components": {}})

    with env["engine"].begin() as db:
        db.execute(sa.update(Document).where(Document.id == doc).values(run=TaskStatus.CANCEL))
    record(last)
    assert read() == (TaskStatus.CANCEL, 1, before[2] + 1)
