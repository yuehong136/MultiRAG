"""Actual document dataflow, source embeddings, SQL publication and continuous citations."""

import asyncio
import re
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import numpy as np
import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, CompilationTemplateGroup, CompilationVersion, Document, Knowledgebase, Task, UserCanvas
from api.db.services.task_service import TaskService
from common import settings
from tests.support.document_ingest import evidence, index_snapshot, post, tasks
from tests.support.document_ingest import ingest_api as ingest_api
from tests.support.document_parse_retirement import parse_api as parse_api
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api

Row = dict[str, Any]


@pytest.mark.parametrize("failure", [False, True])
def test_compiler_reuses_its_first_grouped_extraction_before_publication(ingest_api: Row, monkeypatch: pytest.MonkeyPatch, failure: bool) -> None:
    from core.advanced_rag.knowlege_compile import structure
    from core.flow.compiler import compiler
    from core.svr import knowledge_compilation as worker
    from core.svr import task_executor
    from core.utils.compilation_index import CompilationIndex
    from tests.support.pipeline_dataflow import pipeline_dsl

    env = ingest_api
    tenant, kb, doc, flow = env["owners"][0], env["kb"], env["b"], env["canvas"]
    groups = [uuid4().hex for _ in range(2)]
    ids = [uuid4().hex for _ in groups]
    dsl = pipeline_dsl()
    components = dsl["components"]
    components["Parser:initial"]["obj"]["params"]["setups"]["text&code"]["output_format"] = "text"
    components["Parser:initial"]["downstream"] = ["Compiler:group"]
    components["Compiler:group"] = {
        "upstream": ["Parser:initial"],
        "downstream": [],
        "obj": {"component_name": "Compiler", "params": {"compilation_template_group_ids": groups, "outputs": {"chunks": {"type": "Array<Object>", "value": []}}}},
    }
    dsl["graph"]["nodes"].append(
        {"id": "Compiler:group", "type": "ragNode", "data": {"label": "Compiler", "name": "Compiler_0", "form": {"compilation_template_group_ids": groups}}, "position": {"x": 700, "y": 50}}
    )
    dsl["graph"]["edges"].append({"id": "compile", "source": "Parser:initial", "sourceHandle": "start", "target": "Compiler:group", "targetHandle": "end"})
    with Session(env["engine"]) as db:
        db.get(UserCanvas, flow).dsl = dsl
        db.get(Document, doc).pipeline_id = flow
        for index, (key, tid) in enumerate(zip(groups, ids, strict=True)):
            config = {"kind": "knowledge_graph", "entity": {"fields": [{"type": "place", "description": "Planet"}]}, "rechunk": True, "rechunk_rules": "Select " + str(index)}
            if not index:
                config["relation"] = {"fields": [{"type": "near", "description": "Orbit"}]}
            entry = {"id": tid, "name": tid, "kind": "knowledge_graph", "config": config}
            db.add(CompilationTemplateGroup(id=key, tenant_id=tenant, name=key, scope="file", templates=[entry]))
        db.commit()
    text = "Mars is a planet in the Solar System.\nThe two moons of Mars are Phobos and Deimos."
    env["storage_adapter"].put(kb, "b.txt", text.encode())
    calls: list[str] = []
    encoded: list[str] = []
    formal: list[str] = []

    class Encoder:
        max_length = 8192

        def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
            encoded.extend(texts)
            return np.ones((len(texts), 768), dtype=np.float32), len(texts)

    async def bundle(owner: str, kind: str, *args: Any, **kwargs: Any) -> Any:
        assert owner == tenant
        return Encoder() if kind == "embedding" else SimpleNamespace(max_length=8192)

    async def generate(system: str, user: str, model: Any, **kwargs: Any) -> Row:
        if "Semantic grouping" in system:
            calls.append("group")
            if failure:
                raise RuntimeError("grouping provider unavailable")
            assert "Select 0" in system
            assert re.findall(r"(?m)^\[CHUNK_ID: (.*?)\]$", user) == ["t1", "t2"]
            return {"chunks": [{"id": "c1", "source_chunk_ids": ["t1-t2"], "text": "forged"}], "items": [{"name": "Mars", "source_chunk_ids": ["c1"]}]}
        addresses = re.findall(r"(?m)^\[CHUNK_ID: (.*?)\]$", user)
        assert len(addresses) == 1 and "Mars" in user and "Deimos" in user
        if not formal:
            formal.extend(addresses)
        assert addresses == formal
        if "Known Entities" in system:
            calls.append("edges")
            return {"items": [{"source": "Mars", "target": "Mars", "type": "near", "source_chunk_ids": addresses}]}
        calls.append("later")
        return {"items": [{"name": "Planet", "source_chunk_ids": addresses}]}

    for module in (worker, compiler):
        monkeypatch.setattr(module, "build_named_bundle_async", bundle)
        monkeypatch.setattr(module, "build_default_bundle_async", bundle)
    monkeypatch.setattr(structure, "gen_json", generate)
    settings.docStoreConn.create_idx(env["collection"], kb, 768)
    try:
        assert post(env, [doc])["code"] == 0
        task_id = tasks(env, doc)[0]["id"]
        env["ingest_manifest"]["redis_keys"].extend([f"{flow}-{task_id}-logs", f"dataflow:{task_id}:checkpoint"])
        evidence(env, "manifest", env["ingest_manifest"])
        with Session(env["engine"]) as db:
            task = TaskService.get_task(db, task_id)
            assert task
            task.update(task_type="dataflow", dataflow_id=flow, file=None)
            asyncio.run(task_executor.run_dataflow(db, task, encoder=Encoder(), expected_dim=768))
        with Session(env["engine"]) as db:
            completed = db.get(Task, task_id)
            name = db.get(Knowledgebase, kb).name
            stored = list(db.scalars(select(CompilationRow.payload).where(CompilationRow.doc_id == doc)))
            if failure:
                assert calls == ["group"] and not encoded
                assert completed.progress == -1 and db.get(Document, doc).chunk_num == 0
                assert not stored and not index_snapshot(env)
                return
            assert completed.progress == 1, completed.progress_msg
            assert "Using 1 semantic chunks" in completed.progress_msg
            assert db.get(Document, doc).chunk_num == 1
            assert stored
        assert calls == ["group", "edges", "later"]
        assert len(formal) == 1 and formal[0] not in {"t1", "t2", "c1"}
        assert {row["compilation_template_ids"][0] for row in stored} == set(ids)
        compiled = CompilationIndex(tenant, kb, name).read(stored)
        cited = [row for row in compiled if row.get("source_chunk_ids")]
        assert cited and all(row["source_chunk_ids"] == formal for row in cited)
        physical = index_snapshot(env)
        source = next(row for row in physical if row["pk"] == formal[0])
        assert source["content_with_weight"] == encoded[0] and "forged" not in encoded[0]
        assert "Deimos" in encoded[0] and "Mars" in encoded[0]
        np.testing.assert_allclose(source["q_768_vec"], [1.0] * 768)
        assert all(part in {row["pk"] for row in physical} for record in stored for part in record["parts"])
    finally:
        with Session(env["engine"]) as db:
            db.execute(delete(CompilationRow).where(CompilationRow.kb_id == kb))
            db.execute(delete(CompilationVersion).where(CompilationVersion.kb_id == kb))
            db.execute(delete(CompilationTemplateGroup).where(CompilationTemplateGroup.id.in_(groups)))
            db.commit()
