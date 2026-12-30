"""Owned listener and complete PostgreSQL/Milvus/MinIO/Redis PATCH readbacks."""

import copy
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

import numpy as np
import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.apps.services import dataset_api_service
from api.db.db_models import Document, File, File2Document, Knowledgebase, Task, UserCanvas
from api.db.services.llm_service import LLMBundle
from common import settings
from common.config_utils import CONFIGS
from common.doc_store.document_history import document_history
from core.utils.redis_conn import REDIS_CONN
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_read_service import image_resources as image_resources
from tests.support.document_parser_update import bootstrapped_engine as bootstrapped_engine
from tests.support.document_parser_update import parser_api as parser_api
from tests.support.document_parser_update import parser_database as parser_database
from tests.support.document_parser_update import patch, read_metadata_document, save, snapshot
from tests.support.smoke import smoke_command


def test_partial_raptor_patch_preserves_siblings_and_explicit_zero(parser_api: dict[str, Any]) -> None:
    expected = {"use_raptor": False, "future": None}
    for changes in ({"clustering_threshold": 0.0, "clustering_ratio": 1.0}, {"max_token": 1024}, {"clustering_ratio": 0.0}):
        expected.update(changes)
        saved = patch(parser_api, {"parser_config": {"raptor": changes}})["data"]
        assert saved["parser_config"]["raptor"] == expected
        rows = snapshot(parser_api)["sql"][Document.__tablename__]
        row = next(row for row in rows if row["id"] == parser_api["docs"]["a"])
        assert row["parser_config"]["raptor"] == expected


def test_real_http_save_same_config_and_reset_exact_images(parser_api: dict[str, Any]) -> None:
    env = parser_api
    original = snapshot(env)
    for payload in [{}, {"chunk_method": "naive"}, {"parser_config": {}}, {"parser_config": {"chunk_token_num": 8192, "raptor": {"use_raptor": False}}}]:
        data = patch(env, payload)["data"]
        assert data["state"] == data["run"] == "DONE" and data["enabled"] is False
        assert data["pipeline_id"] is None
        assert data["parser_config"]["unknown"] == [0] and data["parser_config"]["raptor"]["future"] is None
        current = snapshot(env)
        assert current["index"] == original["index"] and current["objects"] == original["objects"] and current["queue"] == original["queue"]
        assert current["sql"][Task.__tablename__] == original["sql"][Task.__tablename__]
    for enabled in (True, False):
        data = patch(env, {"parser_config": {"raptor": {"do_raptor": enabled}}})["data"]
        cfg = data["parser_config"]["raptor"]
        assert cfg["do_raptor"] is enabled and cfg["use_raptor"] is False and cfg["future"] is None
    data = patch(env, {"pipeline_id": env["canvas"]})["data"]
    assert data["pipeline_id"] == env["canvas"] and data["chunk_method"] == "naive"
    assert data["state"] == data["run"] == "UNSTART" and data["enabled"] is False and data["chunk_count"] == data["token_count"] == 0
    current = snapshot(env)
    assert not document_history(settings.docStoreConn, env["collections"]["kb"], env["ids"]["kb"], env["docs"]["a"])
    assert env["storage"].get_bytes(env["ids"]["kb"], "history.png") is None
    for namespace, key in [(env["ids"]["kb"], "a.txt"), (env["ids"]["kb"], "shared.png"), (env["ids"]["foreign"], "foreign.png")]:
        assert env["storage"].get_bytes(namespace, key) is not None
    assert current["index"]["foreign"] == original["index"]["foreign"] and current["queue"] is None
    assert all(row["doc_id"] != env["docs"]["a"] for row in current["sql"][Task.__tablename__])
    for payload in [
        {"pipeline_id": env["canvas"], "parser_config": {"delimiter": ";"}},
        {"parser_config": {"metadata": {"properties": {"year": {"type": "integer"}}}}},
        {"name": "renamed.txt", "meta_fields": {"score": 0}},
    ]:
        assert patch(env, payload)["data"]["pipeline_id"] == env["canvas"]
    assert patch(env, {"pipeline_id": ""})["data"]["pipeline_id"] == ""
    assert patch(env, {"chunk_method": "paper"})["data"]["chunk_method"] == "paper"
    smoke = subprocess.run(smoke_command(), env={**os.environ, "SMOKE_BASE_URL": env["base"]}, capture_output=True, text=True, timeout=60)
    env["parser_record_path"].with_suffix(".smoke.log").write_text(smoke.stdout + smoke.stderr + f"\nexit={smoke.returncode}\n")
    assert smoke.returncode == 0


def test_parser_model_only_update_retains_configuration_results_and_dataset_model(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = parser_api

    @contextmanager
    def scratch_connection() -> Iterator[Session]:
        with Session(env["engine"]) as db:
            yield db
            db.commit()

    monkeypatch.setattr(dataset_api_service, "db_connection", scratch_connection)
    with env["engine"].begin() as db:
        db.execute(
            sa.update(Knowledgebase).where(Knowledgebase.id == env["ids"]["kb"]).values(parser_config={"llm_id": "glm-5-turbo@ZHIPU-AI", "raptor": {"use_raptor": True}, "future": {"keep": False}})
        )
    before = snapshot(env)
    path = env["base"] + f"/api/v1/datasets/{env['ids']['kb']}"
    headers = {"Authorization": "Bearer " + env["tokens"]["owner"]}
    # Synthetic references check HTTP/storage semantics, not provider calls.
    response = requests.put(path, headers=headers, json={"parser_config": {"llm_id": "54"}}, timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0
    expected_kb = {"llm_id": "54", "raptor": {"use_raptor": True}, "future": {"keep": False}}
    assert response.json()["data"]["parser_config"] == expected_kb
    readback = requests.get(path, headers=headers, timeout=30)
    assert readback.status_code == 200 and readback.json()["data"]["parser_config"] == expected_kb
    dataset_changed = snapshot(env)
    assert dataset_changed["sql"][Document.__tablename__] == before["sql"][Document.__tablename__]
    assert next(row["parser_config"] for row in dataset_changed["sql"][Knowledgebase.__tablename__] if row["id"] == env["ids"]["kb"]) == expected_kb
    original = next(row["parser_config"] for row in before["sql"][Document.__tablename__] if row["id"] == env["docs"]["a"])
    result = patch(env, {"parser_config": {"llm_id": "55"}})["data"]
    expected = {**original, "llm_id": "55"}
    assert result["parser_config"] == expected
    assert result["state"] == "DONE" and result["chunk_count"] == 2
    current = snapshot(env)
    assert next(row["parser_config"] for row in current["sql"][Document.__tablename__] if row["id"] == env["docs"]["a"]) == expected
    assert current["sql"][Knowledgebase.__tablename__] == dataset_changed["sql"][Knowledgebase.__tablename__]
    assert current["sql"][Task.__tablename__] == before["sql"][Task.__tablename__]
    for field in ["index", "objects", "queue"]:
        assert current[field] == before[field], field
    # The PATCH helper also verifies the canonical GET through independent HTTP.
    assert patch(env, {"parser_config": {"llm_id": "55"}})["data"]["parser_config"] == expected


def test_pipeline_switch_uses_only_selected_node_parameters(parser_api: dict[str, Any]) -> None:
    env = parser_api
    original, replacement = env["canvas"], uuid4().hex
    env["parser_record"]["manifest"]["canvas"].append(replacement)
    save(env["parser_record_path"], env["parser_record"])
    doc_id = env["docs"]["a"]
    old = {"Parser": {"text&code": {"suffix": ["txt"], "output_format": "json"}}, "TokenChunker": {"chunk_token_size": 64}}
    current = {"Parser": {"text&code": {"suffix": ["txt"], "output_format": "text"}}, "TokenChunker": {"chunk_token_size": 128}}
    with Session(env["engine"]) as db:
        graph = db.get_one(UserCanvas, original)
        db.add(UserCanvas(id=replacement, user_id=graph.user_id, title="Second dataflow", canvas_category="dataflow_canvas", permission="team", dsl=copy.deepcopy(graph.dsl)))
        kb = db.get_one(Knowledgebase, env["ids"]["kb"])
        kb.pipeline_id, kb.parser_config = original, {**current, "llm_id": "dataset", "chunk_token_num": 256, "dataset_only": {}}
        doc = db.get_one(Document, doc_id)
        retained = {**doc.parser_config, "table_column_overrides": {"table_column_mode": "manual", "table_column_roles": {"title": "both"}}, "OldOnly:1": {"enabled": True}}
        doc.pipeline_id, doc.parser_config = original, {**retained, **old}
        db.commit()

    assert patch(env, {"pipeline_id": original})["data"]["parser_config"] == {**retained, **old}
    before = snapshot(env)
    assert patch(env, {"pipeline_id": replacement, "parser_config": {**old, "File": {"name": "foreign"}}}, status=422)["code"] == "DOCUMENT_UPDATE_VALIDATION"
    for invalid in [{"missing": {"enabled": True}}, {"Parser": {"setups": {"outputs": {}}}}, {"TokenChunker": {"chunk_token_size": 0}}]:
        assert patch(env, {"pipeline_id": replacement, "parser_config": invalid}, status=400)["code"] == "DOCUMENT_UPDATE_INVALID"
    assert snapshot(env) == before
    switched = patch(env, {"pipeline_id": replacement, "parser_config": {"chunk_token_num": 768}})["data"]
    expected = {**retained, "chunk_token_num": 768}
    assert switched["parser_config"] == read_metadata_document(env)["parser_config"] == expected
    with Session(env["engine"]) as db:
        doc = db.get_one(Document, doc_id)
        assert doc.pipeline_id == replacement and doc.parser_config == expected
        # Losing access to the old pipeline must not prevent switching to a permitted one.
        db.get_one(UserCanvas, replacement).user_id = env["ids"]["other"]
        db.commit()
    assert patch(env, {"pipeline_id": replacement}, status=404)["code"] == "DOCUMENT_UPDATE_UNAVAILABLE"
    restored = patch(env, {"pipeline_id": original, "parser_config": {"delimiter": "|"}})["data"]
    expected = {**expected, **current, "delimiter": "|"}
    assert restored["parser_config"] == read_metadata_document(env)["parser_config"] == expected
    updated = patch(env, {"parser_config": {"TokenChunker": {"chunk_token_size": 64, "children_delimiters": []}, "Parser": {"text&code": {"output_format": "json"}}, "raptor": {"do_raptor": False}}})[
        "data"
    ]
    expected.update({"TokenChunker": {"chunk_token_size": 64, "children_delimiters": []}, "Parser": old["Parser"], "raptor": {**expected["raptor"], "do_raptor": False}})
    assert updated["parser_config"] == read_metadata_document(env)["parser_config"] == expected
    with Session(env["engine"]) as db:
        doc = db.get_one(Document, doc_id)
        assert doc.pipeline_id == original and doc.parser_config == expected
        assert db.get_one(Knowledgebase, env["ids"]["kb"]).parser_config["llm_id"] == "dataset"


def test_pipeline_switch_rejects_invalid_default_node_snapshot(parser_api: dict[str, Any]) -> None:
    env = parser_api
    for invalid in [{"File": {"name": "other.txt"}}, {"Parser": []}, {"TokenChunker": {"outputs": {}}}]:
        with Session(env["engine"]) as db:
            kb = db.get_one(Knowledgebase, env["ids"]["kb"])
            kb.pipeline_id, kb.parser_config = env["canvas"], invalid
            db.get_one(Document, env["docs"]["a"]).pipeline_id = ""
            db.commit()
        before = snapshot(env)
        assert patch(env, {"pipeline_id": env["canvas"]}, status=400)["code"] == "DOCUMENT_UPDATE_INVALID"
        assert snapshot(env) == before


def test_pipeline_switch_rejects_ambiguous_global_settings(parser_api: dict[str, Any]) -> None:
    env = parser_api
    with Session(env["engine"]) as db:
        canvas = db.get_one(UserCanvas, env["canvas"])
        dsl = copy.deepcopy(canvas.dsl)
        nodes = dsl["components"]
        nodes["metadata"] = nodes.pop("Parser")
        nodes["File"]["downstream"] = nodes["TokenChunker"]["upstream"] = ["metadata"]
        canvas.dsl = dsl
        db.commit()
    before = snapshot(env)
    payload = {"pipeline_id": env["canvas"], "parser_config": {"metadata": {"type": "object", "properties": {}}}}
    assert patch(env, payload, status=400)["code"] == "DOCUMENT_UPDATE_INVALID"
    assert snapshot(env) == before


def test_non_parser_patches_preserve_pipeline_and_history_until_explicit_switch(parser_api: dict[str, Any]) -> None:
    env = parser_api
    doc_id = env["docs"]["a"]
    with Session(env["engine"]) as db:
        db.execute(sa.update(Document).where(Document.id == doc_id).values(pipeline_id=env["canvas"]))
        db.commit()
    before = snapshot(env)
    for payload in [{"name": "published.txt"}, {"meta_fields": {"score": 0}}, {"enabled": True}]:
        data = patch(env, payload)["data"]
        assert data["pipeline_id"] == env["canvas"] and data["chunk_count"] == 2 and data["state"] == "DONE"
        with Session(env["engine"]) as db:
            assert db.get_one(Document, doc_id).pipeline_id == env["canvas"]
        current = snapshot(env)
        assert current["sql"][Task.__tablename__] == before["sql"][Task.__tablename__]
        assert current["objects"] == before["objects"] and current["queue"] == before["queue"]
        assert current["index"]["foreign"] == before["index"]["foreign"]
        assert [row["id"] for row in current["index"]["kb"]["rows"]] == [row["id"] for row in before["index"]["kb"]["rows"]]
    data = patch(env, {"chunk_method": "naive"})["data"]
    assert data["pipeline_id"] == "" and data["chunk_count"] == 0 and data["state"] == "UNSTART"
    with Session(env["engine"]) as db:
        assert db.get_one(Document, doc_id).pipeline_id == ""
    after = snapshot(env)
    assert not document_history(settings.docStoreConn, env["collections"]["kb"], env["ids"]["kb"], doc_id)
    assert after["index"]["foreign"] == before["index"]["foreign"]
    assert env["storage"].get_bytes(env["ids"]["kb"], "history.png") is None
    assert env["storage"].get_bytes(env["ids"]["kb"], "shared.png") is not None


def test_rename_and_enabled_preserve_full_native_history_and_shared_sources(parser_api: dict[str, Any]) -> None:
    env = parser_api
    before = snapshot(env)
    body = patch(env, {"name": "renamed.txt", "enabled": True, "meta_fields": {"score": 0, "tags": ["a,b"]}})
    data = body["data"]
    assert data["enabled"] is True and data["state"] == "DONE" and data["chunk_count"] == 2
    assert data["pipeline_id"] is None and data["meta_fields"] == {"score": 0, "tags": ["a", "b"]}
    current = snapshot(env)
    expected = copy.deepcopy(before["index"]["kb"]["rows"])
    from core.nlp import rag_tokenizer

    title = rag_tokenizer.tokenize("renamed.txt")
    for row in expected:
        if row["doc_id"] == env["docs"]["a"]:
            row.update(docnm_kwd="renamed.txt", title_tks=title, title_sm_tks=rag_tokenizer.fine_grained_tokenize(title), available_int=0 if row["id"].endswith("mother") else 1)
    assert current["index"]["kb"]["rows"] == expected
    assert current["index"]["foreign"] == before["index"]["foreign"] and current["objects"] == before["objects"] and current["queue"] == before["queue"]
    assert current["sql"][Task.__tablename__] == before["sql"][Task.__tablename__]
    with Session(env["engine"]) as db:
        assert db.get(File, env["parser_record"]["manifest"]["files"][0]).name == "renamed.txt"
    assert patch(env, {"enabled": False})["data"]["enabled"] is False


@pytest.mark.parametrize("role", ["owner", "admin"])
def test_canonical_patch_same_mode_config_clear_and_pipeline_presence(parser_api: dict[str, Any], role: str) -> None:
    env = parser_api
    before = snapshot(env)
    data = patch(env, {"chunk_method": "naive", "parser_config": {"chunk_token_num": 512}}, role=role)["data"]
    assert data["chunk_method"] == "naive" and data["parser_config"]["chunk_token_num"] == 512
    assert snapshot(env)["index"] == before["index"] and snapshot(env)["objects"] == before["objects"]
    assert patch(env, {"pipeline_id": env["canvas"]}, role=role)["data"]["pipeline_id"] == env["canvas"]
    data = patch(env, {"pipeline_id": "", "parser_config": {"delimiter": ";"}}, role=role)["data"]
    assert data["pipeline_id"] == "" and data["chunk_method"] == "naive" and data["parser_config"]["delimiter"] == ";" and data["status"] == "0"
    before = snapshot(env)
    assert patch(env, {"pipeline_id": None}, role=role, status=422)["code"] == "DOCUMENT_UPDATE_VALIDATION"
    assert snapshot(env) == before


def test_saved_pipeline_and_builtin_reenter_real_ingest_source_and_worker_chain(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import hashlib
    from types import SimpleNamespace

    import numpy as np
    from pymilvus import MilvusClient

    from api.db.services.task_service import TaskService
    from core.flow.pipeline import Pipeline
    from core.flow.tokenizer.tokenizer import Tokenizer
    from core.svr import task_executor as worker

    env = parser_api
    seen: list[dict[str, Any]] = []
    original_run = Pipeline.run

    async def run(canvas: Pipeline, *args: Any, **kwargs: Any) -> Any:
        assert canvas._tenant_id == env["ids"]["owner"] and canvas._source_document_id == env["docs"]["a"]
        try:
            assert canvas.get_component_obj("TokenChunker")._param.chunk_token_size == 137
            assert canvas.get_component_obj("Parser")._param.setups["text&code"]["suffix"] == ["txt"]
            result = await original_run(canvas, *args, **kwargs)
            seen.append({"path": list(canvas.path), "output": copy.deepcopy(result)})
            return result
        finally:
            canvas._thread_pool.shutdown(wait=True)

    async def embedding(tokenizer: Tokenizer, name: str, chunks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
        assert name == "a.txt" and chunks and any("Original source a" in str(chunk) for chunk in chunks)
        seen.append({"source_name": name, "chunks": copy.deepcopy(chunks)})
        for chunk in chunks:
            chunk["q_768_vec"] = [0.2] * 768
        return chunks, 7

    monkeypatch.setattr(Pipeline, "run", run)
    monkeypatch.setattr(Tokenizer, "_embedding", embedding)
    changes = {"TokenChunker": {"chunk_token_size": 137}, "Parser": {"text&code": {"output_format": "text"}}}
    selected = patch(env, {"pipeline_id": env["canvas"], "parser_config": changes})["data"]
    assert selected["state"] == "UNSTART"
    assert selected["parser_config"] == read_metadata_document(env)["parser_config"]
    assert selected["parser_config"]["TokenChunker"] == changes["TokenChunker"]
    assert selected["parser_config"]["Parser"] == {"text&code": {"output_format": "text", "suffix": ["txt"]}}

    def submit() -> dict[str, Any]:
        response = requests.post(env["base"] + "/api/v1/documents/ingest", json={"doc_ids": [env["docs"]["a"]], "run": 1}, headers={"Authorization": "Bearer " + env["tokens"]["owner"]}, timeout=30)
        assert response.status_code == 200 and response.json() == {"code": 0, "message": "success", "data": True}
        with Session(env["engine"]) as db:
            tasks = list(db.scalars(sa.select(Task).where(Task.doc_id == env["docs"]["a"])))
            assert len(tasks) == 1
            task = TaskService.get_task(db, tasks[0].id)
            assert task is not None
            return task

    task = submit()
    messages = [json.loads(fields.get(b"message", fields.get("message"))) for _, fields in REDIS_CONN.REDIS.xrange(env["queue"])]
    assert messages[-1]["tenant_id"] == env["ids"]["owner"] and messages[-1]["dataflow_id"] == env["canvas"] and messages[-1]["file"] is None
    with Session(env["engine"]) as db:
        doc, canvas = db.get(Document, env["docs"]["a"]), db.get(UserCanvas, env["canvas"])
        expected_digest = hashlib.sha256(json.dumps([canvas.id, canvas.dsl, doc.parser_config, doc.name], sort_keys=True, default=str).encode()).hexdigest()
        assert db.get(Task, task["id"]).digest == expected_digest
    manifest = env["parser_record"]["manifest"]
    manifest["redis_keys"].extend([f"{env['canvas']}-{task['id']}-logs", f"dataflow:{task['id']}:checkpoint"])
    save(env["parser_record_path"], env["parser_record"])
    with Session(env["engine"]) as db:
        task.update(task_type="dataflow", dataflow_id=env["canvas"], file=None)
        asyncio.run(worker.run_dataflow(db, task))
    assert any(item.get("path") == ["File", "Parser", "TokenChunker", "Tokenizer"] for item in seen)
    with Session(env["engine"]) as db:
        doc = db.get(Document, env["docs"]["a"])
        assert doc.token_num == 7 and doc.chunk_num > 0 and db.get(Task, task["id"]).progress == 1
    # Read through a new connection before switching parsers clears the pipeline output.
    cfg = CONFIGS["milvus"]
    reader = MilvusClient(uri=cfg["hosts"], user=cfg.get("username", ""), password=cfg.get("password", ""), db_name=cfg.get("db_name") or "default")
    try:
        hits = reader.search(
            env["collections"]["kb"],
            data=[[0.2] * 768],
            anns_field="q_768_vec",
            filter=f'doc_id == "{env["docs"]["a"]}" and kb_id == "{env["ids"]["kb"]}"',
            output_fields=["content_with_weight"],
            consistency_level="Strong",
            limit=10,
            timeout=30,
        )
        assert any("Original source a" in hit["entity"]["content_with_weight"] for hit in hits[0])
    finally:
        reader.close()
    assert patch(env, {"chunk_method": "naive"})["data"]["pipeline_id"] == ""

    def model(*args: Any, **kwargs: Any) -> Any:
        def encode(texts: list[str]) -> tuple[Any, int]:
            seen.append({"builtin_embedding_input": texts})
            return np.array([[0.2] * 768 for _ in texts]), 3

        return SimpleNamespace(encode=encode, max_length=8192, llm_name="controlled-local-embedding")

    monkeypatch.setattr(worker, "get_model_config_by_type_and_name", lambda *args, **kwargs: {})
    monkeypatch.setattr(worker, "LLMBundle", model)
    task = submit()
    with Session(env["engine"]) as db:
        task.update(task_type="")
        asyncio.run(worker.do_handle_task(db, task))
    assert any("Original source a" in str(item.get("builtin_embedding_input", "")) for item in seen)
    with Session(env["engine"]) as db:
        doc = db.get(Document, env["docs"]["a"])
        assert doc.pipeline_id == "" and doc.parser_id == "naive" and doc.chunk_num > 0
        assert db.get(Task, task["id"]).progress == 1
    env["parser_record"]["real_component_source_chain"] = {"stages": seen, "stores": snapshot(env)}
    save(env["parser_record_path"], env["parser_record"])


@pytest.mark.parametrize("source", ["gmail", "knowledgebase"])
def test_nonlocal_actual_source_address_controls_parser(parser_api: dict[str, Any], source: str) -> None:
    from api.db.services.file2document_service import File2DocumentService

    env = parser_api
    location = "actual-source.eml"
    content = b"From: sender@example.test\nTo: receiver@example.test\nSubject: Original mail\n\nStored email source."
    env["storage"].put(env["ids"]["kb"], location, content)
    env["storage"].put(env["ids"]["kb"], "origin.pdf", b"Original nonlocal catalog file")
    with Session(env["engine"]) as db:
        db.execute(sa.update(File).where(File.id == env["parser_record"]["manifest"]["files"][0]).values(source_type=source, location="origin.pdf", name="linked.pdf"))
        db.execute(sa.update(Document).where(Document.id == env["docs"]["a"]).values(source_type=source, location=location))
        db.commit()
        address = File2DocumentService.get_storage_address(db, doc_id=env["docs"]["a"])
    assert address == (env["ids"]["kb"], location) and env["storage"].get_bytes(*address) == content
    before = snapshot(env)
    assert patch(env, {"chunk_method": "naive", "name": "display.txt", "enabled": True, "meta_fields": {"score": 1}}, status=400)["details"]["outcome"] == "unchanged"
    assert snapshot(env) == before
    assert patch(env, {"chunk_method": "email", "name": "display.txt"})["data"]["chunk_method"] == "email"
    assert env["storage"].get_bytes(*address) == content
    env["parser_record"]["nonlocal_actual_source"] = {"source_type": source, "address": address, "bytes": content, "stores": snapshot(env)}
    save(env["parser_record_path"], env["parser_record"])


@pytest.mark.parametrize("mixed_links", [False, True])
def test_orphan_source_rename_updates_document_and_exact_index(parser_api: dict[str, Any], mixed_links: bool) -> None:
    env = parser_api
    manifest = env["parser_record"]["manifest"]
    private_file, private_link, shared_link = uuid4().hex, uuid4().hex, uuid4().hex
    if mixed_links:
        manifest["files"].append(private_file)
        manifest["links"].extend([private_link, shared_link])
        env["register"]()
        save(env["parser_record_path"], env["parser_record"])
    with Session(env["engine"]) as db:
        db.execute(sa.delete(File).where(File.id == manifest["files"][0]))
        if mixed_links:
            db.add(File(id=private_file, parent_id=env["ids"]["kb"], tenant_id=env["ids"]["owner"], created_by=env["ids"]["owner"], name="private.txt", location="a.txt", type="doc"))
            db.add_all([File2Document(id=private_link, file_id=private_file, document_id=env["docs"]["a"]), File2Document(id=shared_link, file_id=manifest["files"][1], document_id=env["docs"]["a"])])
        db.commit()
    before = snapshot(env)
    payload = {"name": "orphan-renamed.txt", "meta_fields": {"score": 0}}
    result = patch(env, payload)["data"]
    assert result["name"] == payload["name"] and result["meta_fields"] == {"score": 0}
    after = snapshot(env)
    with Session(env["engine"]) as db:
        assert db.get(Document, env["docs"]["a"]).name == payload["name"]
        assert db.get(File, manifest["files"][0]) is None
        assert db.get(File, manifest["files"][1]).name == "b.txt"
        if mixed_links:
            assert db.get(File, private_file).name == payload["name"]
    from core.nlp import rag_tokenizer

    expected = copy.deepcopy(before["index"]["kb"]["rows"])
    title = rag_tokenizer.tokenize(payload["name"])
    for row in expected:
        if row["doc_id"] == env["docs"]["a"]:
            row.update(docnm_kwd=payload["name"], title_tks=title, title_sm_tks=rag_tokenizer.fine_grained_tokenize(title))
    assert after["index"]["kb"]["rows"] == expected
    for field in ["objects", "queue", "redis"]:
        assert after[field] == before[field]
    assert after["index"]["foreign"] == before["index"]["foreign"]
    for model in [Task, File2Document, Knowledgebase]:
        assert after["sql"][model.__tablename__] == before["sql"][model.__tablename__]
    response = requests.get(env["base"] + f"/api/v1/datasets/{env['ids']['kb']}/documents", params={"type": "filter"}, headers={"Authorization": "Bearer " + env["tokens"]["owner"]}, timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0 and response.json()["data"]["total"] == 2
    patch(env, {"name": "parser-rejected.txt", "parser_config": {}}, status=404)
    assert snapshot(env) == after
    env["parser_record"]["orphan_rename_readback"] = after
    save(env["parser_record_path"], env["parser_record"])


def test_orphan_source_parser_update_rejected_and_failed_rename_restored(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = parser_api
    with Session(env["engine"]) as db:
        db.execute(sa.delete(File).where(File.id == env["parser_record"]["manifest"]["files"][0]))
        db.commit()
    before = snapshot(env)
    for parser_patch in [{"parser_config": {}}, {"chunk_method": "paper"}, {"pipeline_id": env["canvas"]}]:
        body = patch(env, {"name": "rejected.txt", **parser_patch}, status=404)
        assert body["code"] == "DOCUMENT_UPDATE_UNAVAILABLE"
        assert snapshot(env) == before
    original_insert = settings.docStoreConn.insert
    attempted = False

    def fail_once(*args: Any, **kwargs: Any) -> Any:
        nonlocal attempted
        if not attempted:
            attempted = True
            return ["Controlled orphan rename index failure"]
        return original_insert(*args, **kwargs)

    monkeypatch.setattr(settings.docStoreConn, "insert", fail_once)
    failure = patch(env, {"name": "failed.txt", "meta_fields": {"score": 0}}, status=500)
    assert attempted and failure["data"]["outcome"] == "unchanged"
    assert snapshot(env) == before
    env["parser_record"]["orphan_failed_rename_readback"] = snapshot(env)
    save(env["parser_record_path"], env["parser_record"])


def test_document_preview_missing_empty_and_storage_uncertainty(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = parser_api
    # Local preview requires a registered source folder; parser-only fixtures
    # otherwise intentionally use a bare namespace without a folder File row.
    env["parser_record"]["manifest"]["files"].append(env["ids"]["kb"])
    env["register"]()
    save(env["parser_record_path"], env["parser_record"])
    with Session(env["engine"]) as db:
        db.add(File(id=env["ids"]["kb"], parent_id=env["ids"]["owner"], tenant_id=env["ids"]["owner"], created_by=env["ids"]["owner"], name="Owned folder", type="folder", location=""))
        db.execute(sa.update(Document).where(Document.id == env["docs"]["a"]).values(status="1"))
        db.commit()
    before = snapshot(env)
    target = (env["ids"]["kb"], "a.txt")
    original_reader = env["storage"].get_bytes
    reads: list[tuple[str, str]] = []
    value: bytes | None = None
    failure = False

    def controlled_read(namespace: str, key: str) -> bytes | None:
        reads.append((namespace, key))
        if (namespace, key) == target:
            if failure:
                raise OSError("private-storage-detail")
            return value
        return original_reader(namespace, key)

    results = []
    with monkeypatch.context() as boundary:
        boundary.setattr(env["storage"], "get_bytes", controlled_read)
        path = env["base"] + f"/api/v1/documents/{env['docs']['a']}/preview"
        for value, failure, status in [(None, False, 404), (b"", False, 200), (None, True, 500)]:
            response = requests.get(path, headers={"Authorization": "Bearer " + env["tokens"]["owner"]}, timeout=30)
            assert response.status_code == status
            assert response.headers["cache-control"] == "no-store"
            if status == 200:
                assert response.content == b""
            else:
                assert response.json() == {"code": 102 if status == 404 else 500, "message": "document not found" if status == 404 else "Document could not be read.", "data": None}
            results.append({"status": response.status_code, "body": response.content})
        for token in [None, env["tokens"]["other"]]:
            reads.clear()
            response = requests.get(path, headers={"Authorization": "Bearer " + token} if token else {}, timeout=30)
            assert response.status_code == (401 if token is None else 404)
            assert reads == []
    assert snapshot(env) == before
    env["parser_record"]["preview_missing_empty_uncertainty"] = results
    save(env["parser_record_path"], env["parser_record"])


def test_orphan_list_keeps_dataset_filters_counts_sort_and_pages(parser_api: dict[str, Any]) -> None:
    env = parser_api
    manifest = env["parser_record"]["manifest"]
    link_id = uuid4().hex
    manifest["links"].append(link_id)
    env["register"]()
    save(env["parser_record_path"], env["parser_record"])
    with Session(env["engine"]) as db:
        db.execute(sa.delete(File).where(File.id == manifest["files"][0]))
        db.add(File2Document(id=link_id, file_id=manifest["files"][1], document_id=env["docs"]["a"]))
        db.commit()
    before = snapshot(env)
    path = env["base"] + f"/api/v1/datasets/{env['ids']['kb']}/documents"
    headers = {"Authorization": "Bearer " + env["tokens"]["owner"]}
    observations = []
    for descending, expected in [(False, ["a", "b"]), (True, ["b", "a"])]:
        received = []
        for page in [1, 2, 3]:
            response = requests.get(path, headers=headers, params={"orderby": "name", "desc": str(descending).lower(), "page_size": 1, "page": page}, timeout=30)
            body = response.json()
            assert response.status_code == 200 and body["code"] == 0 and body["data"]["total"] == 2
            assert len(body["data"]["docs"]) == (1 if page < 3 else 0)
            received.extend(doc["id"] for doc in body["data"]["docs"])
            observations.append({"descending": descending, "page": page, "body": body})
        assert received == [env["docs"][key] for key in expected]
    for params, expected in [({"keywords": "a.txt"}, ["a"]), ({"ids": env["docs"]["b"]}, ["b"]), ({"id": env["docs"]["foreign"]}, [])]:
        response = requests.get(path, headers=headers, params=params, timeout=30)
        body = response.json()
        if expected:
            assert response.status_code == 200 and body["code"] == 0 and body["data"]["total"] == 1
            assert [doc["id"] for doc in body["data"]["docs"]] == [env["docs"][key] for key in expected]
        else:
            assert response.status_code == 200 and body == {"code": 102, "message": f"you don't own the document {env['docs']['foreign']}"}
        observations.append({"params": params, "body": body})
    foreign = requests.get(env["base"] + f"/api/v1/datasets/{env['ids']['foreign']}/documents", headers=headers, timeout=30)
    assert foreign.status_code == 200 and foreign.json()["code"] == 102
    assert snapshot(env) == before
    env["parser_record"]["orphan_list_pages"] = observations
    save(env["parser_record_path"], env["parser_record"])


def test_template_switch_without_counts_keeps_navigation_and_pipeline_until_reset(parser_api: dict[str, Any]) -> None:
    from uuid import uuid4

    from pymilvus import MilvusClient

    from api.db.db_models import CompilationRow, CompilationTemplateGroup
    from api.db.services.compilation_template_group_service import GROUP_FIELD
    from core.utils.compilation_index import CompilationIndex

    env = parser_api
    tenant, kb, doc = env["ids"]["owner"], env["ids"]["kb"], env["docs"]["a"]
    group, template, nav = uuid4().hex, uuid4().hex, uuid4().hex
    assert patch(env, {"pipeline_id": env["canvas"]})["data"]["pipeline_id"] == env["canvas"]
    with Session(env["engine"]) as db:
        source = db.get(Document, doc)
        assert source.chunk_num == source.token_num == 0
        index = CompilationIndex(tenant, kb, db.get(Knowledgebase, kb).name)
        assert index.native and index.collection == env["collections"]["kb"]
        db.add(CompilationTemplateGroup(id=group, tenant_id=tenant, name="Trees", scope="file", templates=[{"name": "Tree", "id": template, "kind": "tree", "config": {}}]))
        (manifest,) = index.write([{"id": nav, "doc_id": kb, "compile_kwd": "dataset_nav", "doc_ids_kwd": [doc], "parent_kwd": "root", "q_768_vec": [0.1] * 768}])
        db.add(CompilationRow(id=nav, tenant_id=tenant, kb_id=kb, doc_id=kb, domain="structure", kind="dataset_nav", payload=manifest))
        db.commit()
    cfg = CONFIGS["milvus"]
    reader = MilvusClient(uri=cfg["hosts"], user=cfg.get("username", ""), password=cfg.get("password", ""), db_name=cfg.get("db_name") or "default")
    try:
        assert reader.get(index.collection, ids=manifest["parts"], output_fields=["parent_kwd"], consistency_level="Strong")[0]["parent_kwd"] == "root"
        patch(env, {"parser_config": {GROUP_FIELD: [group]}})
        with Session(env["engine"]) as db:
            source = db.get(Document, doc)
            assert source.pipeline_id == env["canvas"] and source.parser_config[GROUP_FIELD] == [group]
            assert db.get(CompilationRow, (tenant, kb, nav)) is not None
        assert reader.get(index.collection, ids=manifest["parts"], output_fields=["parent_kwd"], consistency_level="Strong")[0]["parent_kwd"] == "root"
        patch(env, {"pipeline_id": "", "parser_config": {GROUP_FIELD: []}})
        with Session(env["engine"]) as db:
            source = db.get_one(Document, doc)
            assert source.pipeline_id == "" and source.parser_config[GROUP_FIELD] == []
            assert db.get(CompilationRow, (tenant, kb, nav)) is None
        assert not reader.get(index.collection, ids=manifest["parts"], output_fields=["parent_kwd"], consistency_level="Strong")
    finally:
        reader.close()


def test_template_patch_preserves_original_chunks_vectors_and_counts(parser_api: dict[str, Any]) -> None:
    from api.db.db_models import CompilationTemplateGroup
    from api.db.services.compilation_template_group_service import GROUP_FIELD

    env = parser_api
    tenant, kb, doc = env["ids"]["owner"], env["ids"]["kb"], env["docs"]["a"]
    old, new, foreign = uuid4().hex, uuid4().hex, uuid4().hex
    with Session(env["engine"]) as db:
        for group, owner in [(old, tenant), (new, tenant), (foreign, env["ids"]["other"])]:
            db.add(CompilationTemplateGroup(id=group, tenant_id=owner, name=group, scope="file", templates=[{"name": "Tree", "id": uuid4().hex, "kind": "tree", "config": {}}]))
        source = db.get_one(Document, doc)
        source.parser_config = {**source.parser_config, GROUP_FIELD: [old]}
        source.token_num = db.get_one(Knowledgebase, kb).token_num = 41
        db.commit()
    before = snapshot(env)
    assert all(len(row["q_768_vec"]) == 768 for row in before["index"]["kb"]["rows"])
    patch(env, {"parser_config": {"ext": {GROUP_FIELD: [new]}}}, status=422)
    assert snapshot(env) == before
    patch(env, {"parser_config": {GROUP_FIELD: [foreign]}}, status=400)
    assert snapshot(env) == before
    for payload, expected in [
        ({"parser_config": {GROUP_FIELD: [" " + new, new]}}, [new]),
        ({"parser_config": {GROUP_FIELD: []}}, []),
        ({"chunk_method": "naive", "parser_config": {GROUP_FIELD: old}}, [old]),
    ]:
        data = patch(env, payload)["data"]
        assert data["parser_config"][GROUP_FIELD] == expected and data["run"] == "DONE"
        assert data["chunk_count"] == 2 and data["token_count"] == 41
        with Session(env["engine"]) as db:
            source = db.get_one(Document, doc)
            assert source.parser_config[GROUP_FIELD] == expected and source.parser_config["unknown"] == [0]
            assert source.pipeline_id is None and (source.chunk_num, source.token_num, source.process_duration) == (2, 41, 7)
        current = snapshot(env)
        for name in ("index", "objects", "queue", "redis_states"):
            assert current[name] == before[name]
        for model in (Knowledgebase, Task):
            assert current["sql"][model.__tablename__] == before["sql"][model.__tablename__]
    switched = patch(env, {"chunk_method": "book", "parser_config": {GROUP_FIELD: [new]}})["data"]
    assert switched["run"] == "UNSTART" and switched["chunk_count"] == switched["token_count"] == 0
    with Session(env["engine"]) as db:
        source, dataset = db.get_one(Document, doc), db.get_one(Knowledgebase, kb)
        assert source.parser_id == "book" and source.parser_config[GROUP_FIELD] == [new]
        assert (source.chunk_num, source.token_num, dataset.chunk_num, dataset.token_num) == (0, 0, 1, 0)
    after = snapshot(env)
    assert not any(row["doc_id"] == doc for row in after["index"]["kb"]["rows"])
    assert after["index"]["foreign"] == before["index"]["foreign"]


def test_document_pdf_page_selection_roundtrip(parser_api: dict[str, Any]) -> None:
    env = parser_api
    with Session(env["engine"]) as db:
        canvas = db.get_one(UserCanvas, env["canvas"])
        graph = copy.deepcopy(canvas.dsl)
        graph["components"]["Parser"]["obj"]["params"]["setups"]["pdf"] = {"parse_method": "plain_text", "output_format": "json"}
        canvas.dsl = graph
        db.commit()

    def config(pages: Any) -> dict[str, Any]:
        return {"parser_config": {"Parser": {"pdf": {"pages": pages}}}}

    def check(reply: dict[str, Any], expected: list[list[int]]) -> None:
        with Session(env["engine"]) as db:
            document = db.get_one(Document, env["docs"]["a"])
            assert document.pipeline_id == env["canvas"]
            assert reply["data"]["parser_config"] == document.parser_config == read_metadata_document(env)["parser_config"]
            assert document.parser_config["Parser"]["pdf"] == {"parse_method": "plain_text", "output_format": "json", "pages": expected}
            assert db.get_one(UserCanvas, env["canvas"]).dsl == graph

    check(patch(env, {"pipeline_id": env["canvas"], **config([[4, 4], [1, 2], [2, 2]])}), [[1, 2], [4, 4]])
    before = snapshot(env)
    for invalid in ([[1, 2], [3, 0]], [[2, 1]], [[True, 2]], "1-2"):
        assert patch(env, config(invalid), status=400)["code"] == "DOCUMENT_UPDATE_INVALID"
    for method in ("docs@MinerU", "OCR@PaddleOCR", "alias@SoMark", "test@rev@OpenDataLoader"):
        request = config([[1, 2]])
        request["parser_config"]["Parser"]["pdf"].update(parse_method=method, lang="English")
        assert patch(env, request, status=400)["code"] == "DOCUMENT_UPDATE_INVALID"
    assert snapshot(env) == before
    check(patch(env, config([[2, 3], [3, 6]])), [[2, 6]])
    check(patch(env, config([])), [])


@pytest.mark.parametrize("writer", ["rest_switch", "rest_switch_mixed", "legacy_set", "legacy_switch", "legacy_switch_mixed"])
def test_chunk_writers_reject_other_document_before_any_mutation(parser_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, writer: str) -> None:
    env = parser_api
    rows = env["parser_record"]["source_rows"]
    # Document a is disabled, and REST refuses to enable a disabled document's chunks before
    # any scope check. REST switching therefore writes to the enabled document b and disables
    # its chunk, so the scope check is what refuses document a's chunk.
    rest = writer.startswith("rest_switch")
    a, b = (rows[3], rows[1]) if rest else (rows[1], rows[3])
    headers = {"Authorization": "Bearer " + env["tokens"]["owner"]}
    before = snapshot(env)

    def write(ids: list[str]) -> requests.Response:
        if rest:
            return requests.patch(env["base"] + f"/api/v1/datasets/{env['ids']['kb']}/documents/{env['docs']['b']}/chunks", json={"chunk_ids": ids, "available_int": 0}, headers=headers, timeout=20)
        if writer == "legacy_set":
            return requests.post(
                env["base"] + "/v1/chunk/set", json={"doc_id": env["docs"]["a"], "chunk_id": ids[0], "content_with_weight": "Legitimate document A replacement"}, headers=headers, timeout=20
            )
        return requests.post(env["base"] + "/v1/chunk/switch", json={"doc_id": env["docs"]["a"], "chunk_ids": ids, "available_int": 1}, headers=headers, timeout=20)

    response = write([a["id"], b["id"]] if writer.endswith("mixed") else [b["id"]])
    code_field = "code" if writer.startswith("rest_switch") else "retcode"
    assert response.status_code == 200 and response.json()[code_field] != 0
    rejected = snapshot(env)
    assert rejected == before
    env["parser_record"]["writer_target_rejected"] = {"writer": writer, "body": response.json(), "before": before, "after": rejected, "whole_batch_no_effects": True}

    class Provider:
        def encode(self, texts: list[str]) -> tuple[np.ndarray[Any, Any], int]:
            with Session(env["engine"]) as probe:
                with pytest.raises(sa.exc.OperationalError) as held:
                    probe.scalar(sa.select(Document.id).where(Document.id == env["docs"]["a"]).with_for_update(nowait=True))
                assert held.value.orig.sqlstate == "55P03"
            return np.asarray([[0.8] * 768 for _ in texts]), 3

    class Embedding(LLMBundle):
        def __init__(self, db: Session, *args: Any) -> None:
            self.db, self.langfuse, self.max_length = db, None, 8192
            self.llm_name = "controlled-local-embedding"
            self.model_config, self.mdl = {"llm_factory": "Builtin", "llm_name": self.llm_name}, Provider()

    monkeypatch.setitem(vars(sys.modules["api.apps.chunk"]), "LLMBundle", Embedding)
    monkeypatch.setitem(vars(sys.modules["api.apps.chunk"]), "get_tenant_default_model_by_type", lambda *args: {"llm_factory": "Builtin"})
    monkeypatch.setitem(vars(sys.modules["api.apps.chunk"]), "get_model_config_by_type_and_name", lambda *args: {"llm_factory": "Builtin"})
    monkeypatch.setitem(vars(sys.modules["api.apps.chunk"]), "get_model_config_by_id", lambda *args: {"llm_factory": "Builtin"})
    legitimate = write([a["id"]])
    assert legitimate.status_code == 200 and legitimate.json()[code_field] == 0
    after = snapshot(env)
    assert after["sql"] == before["sql"] and after["objects"] == before["objects"] and after["queue"] == before["queue"]
    assert after["index"]["foreign"] == before["index"]["foreign"]
    current = {item["id"]: item for item in after["index"]["kb"]["rows"]}
    original = {item["id"]: item for item in before["index"]["kb"]["rows"]}
    assert current[b["id"]] == original[b["id"]]
    assert current[a["id"]] != original[a["id"]]
    if writer == "legacy_set":
        assert current[a["id"]]["content_with_weight"] == "Legitimate document A replacement" and current[a["id"]]["vector"] and current[a["id"]]["q_768_vec"]
    else:
        assert current[a["id"]]["available_int"] == (0 if rest else 1)
    env["parser_record"]["writer_legitimate_target"] = {"writer": writer, "status": legitimate.status_code, "body": legitimate.json(), "stores": after}
    save(env["parser_record_path"], env["parser_record"])
