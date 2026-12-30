"""HTTP, queue and worker round trips with controlled model results."""

import asyncio
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import Document, Knowledgebase, Task
from common import settings
from core.nlp import search
from core.utils.redis_conn import REDIS_CONN
from tests.support.document_ingest import evidence, index_snapshot, post, source, tasks
from tests.support.document_ingest import ingest_api as ingest_api
from tests.support.document_parse_retirement import parse_api as parse_api
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api
from tests.support.web_consumer import pinned_web_checkout, tsx_runner


def test_manual_raptor_runs_from_dataset_queue_and_publishes_graph(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager

    import numpy as np

    from api.apps import app
    from api.apps.restful_apis import chunk as sdk
    from api.db.db_models import CompilationRow, get_async_db
    from core.advanced_rag.knowlege_compile.raptor import RecursiveAbstractiveProcessing4TreeOrganizedRetrieval as Raptor
    from core.svr import task_executor as worker

    env = ingest_api
    doc_id = env["b"]
    settings.docStoreConn.create_idx(env["collection"], env["kb"], 768)
    rows = [source(env, doc_id, text=f"Source {index}") for index in range(2)]
    stale = source(env, doc_id, text="Old summary without a searchable vector")
    stale.update(raptor_kwd="raptor", raptor_layer_int=1, extra={"raptor_method": "raptor"}, q_768_vec=None)
    assert settings.docStoreConn.insert([*rows, stale], env["collection"], env["kb"]) == []
    before = index_snapshot(env)
    assert next(row for row in before if row["pk"] == stale["pk"])["q_768_vec"] is None
    evidence(env, "manual-raptor-stale", before)
    with Session(env["engine"]) as db:
        db.execute(sa.update(Document).where(Document.id == doc_id).values(run="3", progress=1, chunk_num=2))
        db.commit()

    url = f"{env['base']}/api/v1/datasets/{env['kb']}/index?type=raptor"
    headers = {"Authorization": "Bearer " + env["jwt"]}
    response = requests.post(url, headers=headers, timeout=30)
    body = response.json()
    assert response.status_code == 200 and body["code"] == 0, body
    task_id = body["data"]["task_id"]
    env["ingest_manifest"]["task_ids"].append(task_id)
    evidence(env, "manual-raptor-submit", body)
    assert requests.post(url, headers=headers, timeout=30).json()["code"] != 0
    assert REDIS_CONN.REDIS.xlen(env["queue"]) == 1
    bindings: list[str] = []

    def resolve(db: Session, tenant: str, kind: str, model_id: str) -> dict[str, str]:
        assert tenant == env["owners"][0]
        bindings.append(model_id)
        return {"model": model_id}

    async def chat(self: Raptor, *args: Any) -> str:
        return "Manual summary"

    async def embedding(self: Raptor, text: str) -> np.ndarray:
        return np.array([-0.1] * 768)

    monkeypatch.setattr(settings, "get_svr_queue_names", lambda: [env["queue"]])
    monkeypatch.setattr(worker, "UNACKED_ITERATOR", None)
    monkeypatch.setattr(worker, "get_model_config_by_type_and_name", resolve)
    monkeypatch.setattr(worker, "LLMBundle", lambda *args, **kwargs: SimpleNamespace(max_length=4096, encode=lambda texts: ([[0.1] * 768], 2)))
    monkeypatch.setattr(Raptor, "_chat", chat)
    monkeypatch.setattr(Raptor, "_embedding_encode", embedding)

    async def consume() -> None:
        with Session(env["engine"]) as db:
            delivery, task = await worker.collect(db)
            assert task["id"] == task_id and task["task_type"] == "raptor" and doc_id in task["doc_ids"]
            await worker.do_handle_task(db, task)
            delivery.ack()

    try:
        asyncio.run(consume())
        assert "kb-chat" in bindings and "doc-chat" not in bindings
        after = index_snapshot(env)
        [summary] = [item for item in after if item.get("raptor_kwd") == "raptor"]
        assert stale["pk"] not in {item["pk"] for item in after}
        assert summary["doc_id"] == doc_id and summary["content_with_weight"] == "Manual summary"
        assert summary["q_768_vec"] == summary["vector"] == pytest.approx([-0.1] * 768)
        monkeypatch.setattr(search, "async_db_connection", asynccontextmanager(app.dependency_overrides[get_async_db]))
        monkeypatch.setattr(settings, "retriever", search.Dealer(settings.docStoreConn))
        monkeypatch.setattr(sdk, "label_question", lambda *args: {})
        monkeypatch.setattr(sdk, "get_model_config_by_type_and_name", lambda *args: {})
        monkeypatch.setattr(sdk, "LLMBundle", lambda *args, **kwargs: SimpleNamespace(encode_queries=lambda question: ([-0.1] * 768, 1)))
        payload = {"dataset_ids": [env["kb"]], "question": "summary", "search_mode": {"type": "dense"}, "similarity_threshold": 0.5}
        result = requests.post(env["base"] + "/api/v1/retrieval", headers=headers, json=payload, timeout=30).json()
        assert result["code"] == 0 and [chunk["content"] for chunk in result["data"]["chunks"]] == ["Manual summary"], result
        evidence(env, "manual-raptor-search", result)
        [graph] = [item for item in after if item.get("compile_kwd") == "raptor_graph"]
        [node] = json.loads(graph["content_with_weight"])["entities"]
        assert node["description"] == "Manual summary" and set(node["source_chunk_ids"]) == {row["pk"] for row in rows}
        with Session(env["engine"]) as db:
            assert db.get(Task, task_id).progress == 1
            assert db.get(Knowledgebase, env["kb"]).parser_config["raptor"]["use_raptor"]
        evidence(env, "manual-raptor-readback", {"models": bindings, "summary": summary, "graph": graph})
    finally:
        with Session(env["engine"]) as db:
            db.execute(sa.delete(Task).where(Task.id == task_id))
            db.execute(sa.delete(CompilationRow).where(CompilationRow.kb_id == env["kb"]))
            db.commit()


@pytest.mark.parametrize("web", [False, pytest.param(True, marks=pytest.mark.external_consumer)])
def test_pageindex_http_configuration_worker_and_search(ingest_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, web: bool) -> None:
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    import numpy as np

    from api.apps import app
    from api.apps.restful_apis import chunk as sdk
    from api.apps.services import dataset_search_service
    from api.db.db_models import DocumentMetadata, get_async_db
    from core.prompts import generator
    from core.svr import task_executor as worker

    env = ingest_api
    doc_id, dataset = env["b"], env["kb"]
    headers = {"Authorization": "Bearer " + env["jwt"]}
    env["storage_adapter"].put(dataset, "b.txt", b"Intro passage|Evidence")
    response = requests.patch(
        f"{env['base']}/api/v1/datasets/{dataset}/documents/{doc_id}",
        headers=headers,
        # The model below indexes two records. A plain pipe only guides token-budget splitting.
        json={"parser_config": {"toc_extraction": True, "chunk_token_num": 1, "delimiter": "`|`"}},
        timeout=30,
    )
    assert response.status_code == 200 and response.json()["code"] == 0, response.text
    assert post(env, [doc_id])["code"] == 0
    [persisted] = tasks(env, doc_id)

    # Run the real text parser and embedding pipeline, controlling only model
    # replies. Dense retrieval should find only the first passage.
    def encode(texts: list[str]) -> tuple[np.ndarray, int]:
        return np.asarray([[-1.0 if text.strip() == "Evidence" else 1.0] * 768 for text in texts]), len(texts)

    model = SimpleNamespace(max_length=8192, encode=encode, encode_queries=lambda question: ([1.0] * 768, 1))
    replies = iter([[{"title": "Evidence", "chunk_id": 1}], [{"title": "Evidence", "level": 1}], [{"score": 5}], [{"score": 5}], [{"score": 5}]])

    async def gen_json(prompt: str, text: str, chat_mdl: Any, *args: Any, **kwargs: Any) -> Any:
        assert chat_mdl is model and "Evidence" in text
        return next(replies)

    monkeypatch.setattr(settings, "get_svr_queue_names", lambda: [env["queue"]])
    monkeypatch.setattr(worker, "UNACKED_ITERATOR", None)
    monkeypatch.setattr(generator, "gen_json", gen_json)
    for module in (worker, sdk):
        monkeypatch.setattr(module, "get_model_config_by_type_and_name", lambda *args: {})
        monkeypatch.setattr(module, "LLMBundle", lambda *args, **kwargs: model)
    monkeypatch.setattr(sdk, "get_tenant_default_model_by_type", lambda *args: {})
    monkeypatch.setattr(sdk, "label_question", lambda *args: {})
    monkeypatch.setattr(search, "async_db_connection", asynccontextmanager(app.dependency_overrides[get_async_db]))
    monkeypatch.setattr(settings, "retriever", search.Dealer(settings.docStoreConn))

    async def consume() -> None:
        with Session(env["engine"]) as db:
            delivery, task = await worker.collect(db)
            assert task["id"] == persisted["id"] and task["parser_config"]["toc_extraction"]
            await worker.do_handle_task(db, task)
            delivery.ack()

    asyncio.run(consume())
    rows = index_snapshot(env)
    [toc] = [row for row in rows if row.get("toc_kwd") == "toc"]
    assert sorted(row["content_with_weight"].strip() for row in rows if row.get("toc_kwd") != "toc") == ["Evidence", "Intro passage"]
    [target] = [row for row in rows if row["content_with_weight"].strip() == "Evidence"]
    assert toc["available_int"] == 0 and json.loads(toc["content_with_weight"])[0]["ids"] == [target["pk"]]
    payload = {"dataset_ids": [dataset], "question": "Evidence", "search_mode": {"type": "dense"}, "similarity_threshold": 0.5}
    for enhance in (False, True):
        result = requests.post(env["base"] + "/api/v1/retrieval", headers=headers, json={**payload, "toc_enhance": enhance}, timeout=30)
        body = result.json()
        evidence(env, f"pageindex-{enhance}", {"readback": rows, "body": body})
        assert result.status_code == 200 and body["code"] == 0, body
        chunks = body["data"]["chunks"]
        assert sorted(chunk["content"].strip() for chunk in chunks) == (["Evidence", "Intro passage"] if enhance else ["Intro passage"])
        assert all(chunk["document_id"] == doc_id and chunk["dataset_id"] == dataset for chunk in chunks)
    with Session(env["engine"]) as db:
        db.merge(DocumentMetadata(id=doc_id, tenant_id=env["owners"][0], kb_id=dataset, meta_fields={"section": "match"}))
        db.commit()
    monkeypatch.setattr(dataset_search_service, "_bundle", AsyncMock(return_value=model))
    monkeypatch.setattr(dataset_search_service, "label_question", lambda *args: {})
    if web:
        checkout, _ = pinned_web_checkout()
        result = subprocess.run(
            [str(tsx_runner(checkout)), "--tsconfig", str(checkout / "tsconfig.app.json"), str(Path(__file__).resolve().parents[1] / "support/pageindex_web_consumer.mts")],
            cwd=checkout,
            env={**os.environ, "PAGEINDEX_TEST": json.dumps({"root": str(checkout), "base": env["base"], "token": env["jwt"], "kb": dataset, "doc": doc_id})},
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert next(replies, None) is None
        return
    for route in ("/api/v1/datasets/search", f"/api/v1/datasets/{dataset}/search"):
        for selected, value in ((doc_id, "match"), (doc_id, "missing"), (env["c"], "match")):
            criteria = {"method": "manual", "manual": [{"key": "section", "op": "=", "value": value}]}
            web_payload = {**payload, "similarity_threshold": 0, "doc_ids": [selected], "meta_data_filter": criteria, "toc_enhance": True}
            response = requests.post(env["base"] + route, headers=headers, json=web_payload, timeout=30)
            body = response.json()
            evidence(env, f"pageindex-web-{selected}-{value}-{route.count('/')}", body)
            assert response.status_code == 200 and body["code"] == 0, body
            expected = ["Evidence", "Intro passage"] if selected == doc_id and value == "match" else []
            assert sorted(chunk["text"].strip() for chunk in body["data"]["chunks"]) == expected, body
    assert next(replies, None) is None


def test_stream_lag_ignores_own_or_cancelled_work_and_stop_preserves_history(ingest_api: dict[str, Any]) -> None:
    from api.db.services.document_service import DocumentService, get_pending_task_count, get_queue_length
    from common.constants import SVR_CONSUMER_GROUP_NAME
    from core.utils.task_runtime import TASK_CANCEL_MARKER

    env = ingest_api
    first, second = env["b"], env["c"]
    REDIS_CONN.REDIS.xgroup_create(env["queue"], SVR_CONSUMER_GROUP_NAME, id="0", mkstream=True)
    assert post(env, [first, second])["code"] == 0
    [first_task] = tasks(env, first)
    [second_task] = tasks(env, second)
    assert REDIS_CONN.queue_info(env["queue"], SVR_CONSUMER_GROUP_NAME)["lag"] == 2
    with Session(env["engine"]) as db:
        db.execute(sa.update(Task).where(Task.id == second_task["id"]).values(progress_msg="12:34:56 created task raptor", task_type="raptor"))
        db.execute(sa.update(Document).where(Document.id == second).values(progress=1))
        db.commit()
        assert get_pending_task_count(db, 1) == 0
        assert get_queue_length(db, 0) == 2
        DocumentService.update_progress_immediately(db, [{"id": first}, {"id": second}])

    def read(doc_id: str) -> str:
        with env["engine"].connect() as db:
            return db.execute(sa.select(Document.progress_msg).where(Document.id == doc_id)).scalar_one()

    assert read(first) == "1 tasks are ahead in the queue..."
    assert read(second) == "12:34:56 created task raptor\n1 tasks are ahead in the queue..."
    with Session(env["engine"]) as db:
        db.execute(sa.update(Task).where(Task.id == first_task["id"]).values(progress_msg="Previously submitted"))
        db.commit()
    for _ in range(2):
        assert post(env, [first], run=2)["code"] == 0
        [stopped] = tasks(env, first)
        assert stopped["progress"] == -1 and stopped["progress_msg"].startswith("Previously submitted")
        assert stopped["progress_msg"].count(TASK_CANCEL_MARKER) == 1
        assert read(first).startswith("1 tasks are ahead") and read(first).count(TASK_CANCEL_MARKER) == 1

    assert REDIS_CONN.queue_info(env["queue"], SVR_CONSUMER_GROUP_NAME)["lag"] == 2
    with Session(env["engine"]) as db:
        assert get_queue_length(db, 0) == 1
        DocumentService.update_progress_immediately(db, [{"id": second}])
    assert read(second).endswith("0 tasks are ahead in the queue...")
    for _ in range(2):
        response = requests.post(
            f"{env['base']}/api/v1/datasets/{env['kb']}/documents/stop",
            headers={"Authorization": "Bearer " + env["jwt"]},
            json={"document_ids": [second]},
            timeout=30,
        )
        assert response.status_code == 200 and response.json()["code"] == 0, response.text
        assert not tasks(env, second)
        assert read(second).startswith("12:34:56 created task raptor") and read(second).count(TASK_CANCEL_MARKER) == 1
    with Session(env["engine"]) as db:
        assert get_queue_length(db, 0) == 0
    evidence(env, "cancel-history", {"first": read(first), "second": read(second), "redis_lag": REDIS_CONN.queue_info(env["queue"], SVR_CONSUMER_GROUP_NAME)["lag"]})
