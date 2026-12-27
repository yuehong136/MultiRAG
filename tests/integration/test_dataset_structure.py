"""Production HTTP, PostgreSQL, Redis worker and Milvus dataset structure contracts."""

import asyncio
from pathlib import Path
from runpy import run_path
from typing import Any
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Engine, inspect, select, update
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, Document, Knowledgebase, PipelineOperationLog, UserTenant
from api.db.services import dataset_structure_service as jobs
from common.constants import STRUCTURE_TASKS, TaskStatus
from core.svr import task_executor
from core.utils.compilation_index import CompilationIndex
from tests.support.dataset_search_http import request
from tests.support.dataset_search_http import search_api as search_api
from tests.support.dataset_structure import consume, execute, graph, index_request, parts
from tests.support.dataset_structure import structures as structures
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api

Data = dict[str, Any]


def test_migration(bootstrapped_engine: Engine) -> None:
    migration = run_path(str(Path(__file__).resolve().parents[2] / "configs/alembic/versions/dataset_structure_tasks.py"))
    expected = {f"{name}_task_{suffix}" for name in STRUCTURE_TASKS for suffix in ("id", "finish_at")}
    with Session(bootstrapped_engine) as db:
        tenant, kb = uuid4().hex, uuid4().hex
        db.add(Knowledgebase(id=kb, name=f"old_{kb}", tenant_id=tenant, created_by=tenant, embd_id="test", artifact_task_id=kb))
        db.flush()
        conn = db.connection()

        def columns() -> set[str]:
            return {c["name"] for c in inspect(conn).get_columns(Knowledgebase.__tablename__, schema="usr_ai")}

        with Operations.context(MigrationContext.configure(conn)):
            for _ in range(2):
                migration["downgrade"]()
                assert not columns() & expected
                migration["upgrade"]()
                assert columns() >= expected
                assert db.scalar(select(Knowledgebase.artifact_task_id).where(Knowledgebase.id == kb)) == kb
        db.rollback()


def _all_sources(env: Data) -> None:
    assert len(env["index"].read(env["source"])) == 36
    with Session(env["engine"]) as db:
        published = db.scalars(select(CompilationRow.payload).where(CompilationRow.kb_id == env["dataset"], CompilationRow.domain == "structure_kb"))
        assert parts(env) == {pk for m in published for pk in m["parts"]}


def test_graph_build_all_and_individual_kinds(structures: Data) -> None:
    env = structures
    base = "/artifacts/structure"
    for kind in ("", "invalid", "structure"):
        assert request(env, "GET", base, params={"kind": kind}).status_code == 400
    assert request(env, "GET", base, params={"kind": "graph"}, token="invalid").status_code in {401, 403}
    other = {**env, "dataset": env["foreign"]}
    assert request(other, "GET", base, params={"kind": "graph"}).status_code == 404
    for method in ("POST", "GET", "DELETE"):
        assert request(other, method, "/index", params={"type": "structure"}).json()["code"] != 0
    assert graph(env, "graph") == {"templates": [], "kind": "knowledge_graph", "stale": False, "can_write": True}
    assert request(env, "POST", "/index", params={"type": "dataset_merge"}).json()["code"] != 0
    previous: set[str] = set()
    for name, kind in (
        ("structure_graph", "graph"),
        ("structure_mindmap", "mindmap"),
        ("timeline", "timeline"),
        ("session_graph", "session_graph"),
        ("session_essence", "session_essence"),
        ("structure", "knowledge_graph"),
    ):
        task = execute(env, name)
        data = graph(env, kind)
        assert data["can_write"] and not data["stale"]
        expected = {t["id"]: t["name"] for t in env["templates"] if t["kind"] == data["kind"]}
        assert {t["template_id"]: t["template_name"] for t in data["templates"]} == expected and expected
        for item in data["templates"]:
            assert len(item["relations"]) == 2
            assert {r["to"] for r in item["relations"]} == {item["template_name"]}
            node = next(e for e in item["entities"] if e["name"] == item["template_name"])
            assert set(node["source_doc_ids"]) == set(env["documents"])
            assert {entry["document_id"] for entry in node["sources"]} == set(env["documents"])
            assert next(entry["document_name"] for entry in node["sources"] if entry["document_id"] == env["documents"][1]) == "second.txt"
        if kind == "graph":
            for keyword in ("STARS", "tar"):
                result = request(env, "GET", base, params={"kind": kind, "keywords": keyword})
                assert result.status_code == 200, result.text
                (focused,) = result.json()["data"]["templates"]
                assert focused["template_name"] == "Stars"
                assert {e["name"] for e in focused["entities"]} == {"Stars", "West", "East"}
                assert {s["document_id"] for e in focused["entities"] for s in e["sources"]} == set(env["documents"])
            assert request(env, "GET", base, params={"kind": "timeline", "keywords": "Stars"}).json()["data"]["templates"] == []
        with Session(env["engine"]) as db:
            kb = db.get(Knowledgebase, env["dataset"])
            assert getattr(kb, f"{name}_task_id") == task and getattr(kb, f"{name}_task_finish_at")
            assert db.scalar(
                select(PipelineOperationLog.id).where(PipelineOperationLog.kb_id == env["dataset"], PipelineOperationLog.pipeline_title == STRUCTURE_TASKS[name], PipelineOperationLog.progress == 1)
            )
        _all_sources(env)
        updated = parts(env)
        if name == "structure":
            assert previous.isdisjoint(updated) and len(updated) == len(previous) == 6
        else:
            assert updated > previous
        previous = updated
    index_request(env, "DELETE", "structure_mindmap")
    assert len(parts(env)) == 5 and not graph(env, "mind_map")["templates"]
    index_request(env, "DELETE", "structure")
    assert index_request(env, "GET", "structure") == {} and not parts(env)
    _all_sources(env)


def test_concurrency_pause_stale_permissions_and_rollback(structures: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    env = structures

    def reject(job: str = "structure", method: str = "POST", **params: Any) -> None:
        response = request(env, method, "/index", params={"type": job, **params})
        assert response.json()["code"] != 0, response.text

    with monkeypatch.context() as patch:
        patch.setattr(jobs.REDIS_CONN, "queue_product", lambda *args, **kwargs: False)
        reject()
        assert index_request(env, "GET", "structure") == {}
    with Session(env["engine"]) as db:
        tenant = env["owners"][0]
        role = select(UserTenant).where(UserTenant.tenant_id == tenant, UserTenant.user_id == tenant)
        db.scalars(role).one().role = "normal"
        db.commit()
        assert not graph(env, "mindmap")["can_write"]
        reject()
        reject(method="DELETE")
        db.scalars(role).one().role = "owner"
        db.commit()
    execute(env, "structure_graph")
    prior = parts(env)
    task = index_request(env, "POST", "structure_graph")["task_id"]
    reject("structure_graph")
    reject()
    reject(method="DELETE")
    reject("structure_graph", method="DELETE", task_id="stale")
    index_request(env, "DELETE", "structure_graph", task_id=task, wipe="false")
    assert parts(env) == prior and index_request(env, "GET", "structure_graph")["progress"] < 0
    with Session(env["engine"]) as db:
        assert asyncio.run(task_executor.collect(db)) == (None, None)
    with monkeypatch.context() as patch:
        original = CompilationIndex.write

        def racing(index: CompilationIndex, rows: list[Data]) -> list[Data]:
            records = original(index, rows)
            index_request(env, "DELETE", "structure_graph", wipe="false")
            return records

        patch.setattr(CompilationIndex, "write", racing)
        index_request(env, "POST", "structure_graph")
        consume(env)
        assert index_request(env, "GET", "structure_graph")["progress"] < 0
        assert parts(env) == prior
    with monkeypatch.context() as patch:

        def partial(index: CompilationIndex, rows: list[Data]) -> list[Data]:
            return []

        patch.setattr(CompilationIndex, "read", partial)
        index_request(env, "POST", "structure_graph")
        consume(env)
        assert index_request(env, "GET", "structure_graph")["progress"] < 0
        assert parts(env) == prior
    replacement = execute(env, "structure_graph")
    assert replacement != task and prior.isdisjoint(parts(env))
    with Session(env["engine"]) as db:
        index_request(env, "POST", "structure")
        db.execute(update(Document).where(Document.kb_id == env["dataset"]).values(status="0"))
        db.commit()
        assert asyncio.run(task_executor.collect(db)) == (None, None)
        assert index_request(env, "GET", "structure")["progress"] < 0
        assert graph(env, "graph")["stale"] and graph(env, "graph")["templates"] == []
        reject()
        db.execute(update(Document).where(Document.kb_id == env["dataset"]).values(status="1", run=TaskStatus.DONE.value))
        db.commit()
    with Session(env["engine"]) as db:
        kb = db.get(Knowledgebase, env["dataset"])
        assert kb
        kb.permission = "team"
        guest_id = uuid4().hex
        guest = UserTenant(id=guest_id, tenant_id=tenant, user_id=env["owners"][1], role="normal", invited_by=tenant)
        db.add(guest)
        db.commit()
        try:
            shared = request(env, "GET", "/artifacts/structure", params={"kind": "graph"}, token=env["api_key"]).json()["data"]
            assert shared["templates"] and not shared["can_write"]
            for method in ("POST", "DELETE"):
                assert request(env, method, "/index", params={"type": "structure"}, token=env["api_key"]).json()["code"] != 0
        finally:
            db.delete(guest)
            db.commit()
    assert not graph(env, "graph")["stale"]
    assert len(graph(env, "graph")["templates"]) == 2
    _all_sources(env)
