"""Production HTTP, PostgreSQL, Redis worker and Milvus dataset structure contracts."""

import asyncio
import json
from pathlib import Path
from runpy import run_path
from typing import Any
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Engine, inspect, select, update
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, CompilationTemplateGroup, Document, Knowledgebase, PipelineOperationLog, Task, UserTenant
from api.db.services import dataset_structure_service as jobs
from api.db.services.pipeline_operation_log_service import PipelineOperationLogService
from api.db.services.task_service import GRAPH_RAPTOR_FAKE_DOC_ID
from common.constants import STRUCTURE_TASKS, TaskStatus
from core.svr import task_executor
from core.svr.dataset_structure import merge_graph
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
        db.add(Knowledgebase(id=kb, name=f"old_{kb}", tenant_id=tenant, created_by=tenant, embd_id="test", wiki_task_id=kb))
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
                assert db.scalar(select(Knowledgebase.wiki_task_id).where(Knowledgebase.id == kb)) == kb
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
            assert updated == previous and len(updated) == 30
            assert sum(map(len, env["encoder"].calls)) == 30
        else:
            assert updated > previous
        previous = updated
    index_request(env, "DELETE", "structure_mindmap")
    assert len(parts(env)) == 25 and not graph(env, "mind_map")["templates"]
    index_request(env, "DELETE", "structure")
    assert index_request(env, "GET", "structure") == {} and not parts(env)
    _all_sources(env)


@pytest.mark.parametrize(("entry", "job", "legacy", "size"), [("graph", "structure_graph", "graphrag_task_id", 10), ("mindmap", "structure_mindmap", "mindmap_task_id", 5)])
def test_graph_and_mindmap_entries_build_structures(structures: Data, entry: str, job: str, legacy: str, size: int) -> None:
    env = structures
    foreign = {**env, "dataset": env["foreign"]}
    assert index_request(env, "GET", entry) == {}
    for supplied in (entry, entry.upper(), entry.title()):
        for method in ("POST", "GET", "DELETE"):
            assert request(foreign, method, "/index", params={"type": supplied}).json()["message"] == "no authorization"
        task = index_request(env, "POST", supplied)["task_id"]
        with Session(env["engine"]) as db:
            kb, queued = db.get(Knowledgebase, env["dataset"]), db.get(Task, task)
            assert kb and getattr(kb, f"{job}_task_id") == task and not getattr(kb, legacy)
            assert queued and queued.task_type == job and queued.doc_id == GRAPH_RAPTOR_FAKE_DOC_ID
        assert index_request(env, "GET", supplied) == index_request(env, "GET", job)
        assert request(env, "POST", "/index", params={"type": supplied}).json()["code"] != 0
        index_request(env, "DELETE", supplied, task_id=task, wipe="false")
        assert index_request(env, "GET", supplied)["progress"] < 0
        with Session(env["engine"]) as db:
            assert asyncio.run(task_executor.collect(db)) == (None, None)
    execute(env, entry)
    assert len(parts(env)) == size and graph(env, entry)["templates"]
    _all_sources(env)
    index_request(env, "DELETE", entry)
    assert index_request(env, "GET", entry) == {} and not parts(env) and not graph(env, entry)["templates"]
    _all_sources(env)


def test_graph_clear_also_removes_graphrag_rows_but_no_compiled_ones(structures: Data) -> None:
    env = structures

    def kinds() -> list[str]:
        rows = env["reader"].query(env["collections"]["dataset"], filter='knowledge_graph_kwd != ""', output_fields=["knowledge_graph_kwd"], consistency_level="Strong")
        return sorted(row["knowledge_graph_kwd"] for row in rows)

    seeded = ["graph", "mind_map", "subgraph", "subgraph"]
    execute(env, "graph")
    execute(env, "mindmap")
    assert kinds() == seeded and len(parts(env)) == 15
    index_request(env, "DELETE", "mindmap")
    assert kinds() == seeded and len(parts(env)) == 10
    index_request(env, "DELETE", "graph", wipe="false")
    assert kinds() == seeded and len(parts(env)) == 10
    index_request(env, "DELETE", "graph")
    assert kinds() == ["mind_map"] and not parts(env)
    _all_sources(env)


def test_deprecated_graph_routes_follow_the_structure_task(structures: Data) -> None:
    env = structures
    started = request(env, "POST", "/run_graphrag").json()
    assert started["code"] == 0 and set(started["data"]) == {"graphrag_task_id"}, started
    env["task_ids"].append(started["data"]["graphrag_task_id"])
    assert request(env, "GET", "/trace_graphrag").json()["data"] == index_request(env, "GET", "structure_graph")
    consume(env)
    assert request(env, "GET", "/trace_graphrag").json()["data"]["progress"] == 1 and graph(env, "graph")["templates"]


def test_graph_needs_a_compiled_document(structures: Data) -> None:
    env = structures
    with Session(env["engine"]) as db:
        db.execute(update(CompilationTemplateGroup).where(CompilationTemplateGroup.id == env["group_id"]).values(templates=[t for t in env["templates"] if t["kind"] == "timeline"]))
        db.commit()
    for entry in ("graph", "mindmap"):
        response = request(env, "POST", "/index", params={"type": entry}).json()
        assert response["code"] != 0 and response["message"] == "No eligible compiled document structures."
        assert index_request(env, "GET", entry) == {}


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
    # A new embedding generation forces an actual staged replacement.
    env["encoder"].version = "local-v2"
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


def _sql(env: Data, domain: str = jobs.DOMAIN) -> list[Data]:
    with Session(env["engine"]) as db:
        return list(db.scalars(select(CompilationRow.payload).where(CompilationRow.tenant_id == env["owners"][0], CompilationRow.kb_id == env["dataset"], CompilationRow.domain == domain)))


def _insert_sources(env: Data, rows: list[Data]) -> list[Data]:
    records: list[Data] = env["index"].write(rows)
    with Session(env["engine"]) as db:
        for record in records:
            db.add(CompilationRow(tenant_id=env["owners"][0], kb_id=env["dataset"], domain="structure", kind=record["compile_kwd"], id=record["id"], doc_id=record["doc_id"], payload=record))
        db.commit()
    return records


def _check_publication(env: Data, count: int) -> dict[str, str]:
    rows = _sql(env)
    assert len(rows) == count and all(len(row["parts"]) == 1 for row in rows)
    physical = env["reader"].query(
        env["index"].collection,
        filter='scope_kwd == "dataset"',
        consistency_level="Strong",
        output_fields=["pk", "doc_id", "compile_tenant", "kb_id", "scope_kwd", "compile_kwd", "available_int", "compile_payload", "q_768_vec"],
    )
    expected = {row["parts"][0]: row for row in rows}
    assert parts(env) == {r["pk"] for r in physical} == set(expected)
    for part in physical:
        row = expected[part["pk"]]
        body = json.loads(part["compile_payload"])
        assert part["kb_id"] == part["doc_id"] == env["dataset"] and part["compile_tenant"] == env["owners"][0]
        assert part["scope_kwd"] == body["scope_kwd"] == row["scope_kwd"] == "dataset" and part["available_int"] == 0
        assert part["compile_kwd"] == row["compile_kwd"] == body["compile_kwd"] == "hypergraph"
        assert row["id"] == body["id"] and row["compilation_template_ids"] == body["compilation_template_ids"]
        assert body["content_ltks"] and row["vector_field"] == "q_768_vec" and len(part["q_768_vec"]) == 768
        assert list(part["q_768_vec"]) == ([1, 0] if row.get("name_kwd") == "stars" else [0, 1]) + [0] * 766
        payload = json.loads(body["content_with_weight"])
        assert [s["document_id"] for s in payload["sources"]] == row["input_document_ids"] == body["doc_ids_kwd"] == body["source_doc_ids"]
        assert {k for s in payload["sources"] for k in s["chunk_ids"]} == set(body["source_chunk_ids"])
    return {row["id"]: row["parts"][0] for row in rows}


def test_reuse_repair_recompile_and_delete_all_sources(structures: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    env = structures
    first, second = env["documents"]
    execute(env, "structure_graph")
    initial = _check_publication(env, 10)
    env["encoder"].calls.clear()
    execute(env, "structure_graph")
    assert _check_publication(env, 10) == initial and not env["encoder"].calls

    # A present manifest cannot hide a missing immutable Milvus part.
    missing = next(m for m in _sql(env) if m.get("name_kwd") == "stars")
    env["index"].remove_verified([missing])
    assert request(env, "GET", "/artifacts/structure", params={"kind": "graph"}).status_code == 409
    execute(env, "structure_graph")
    repaired = _check_publication(env, 10)
    assert repaired.keys() == initial.keys() and {k for k, v in repaired.items() if initial[k] != v} == {missing["id"]}
    assert env["encoder"].calls == [["Stars"]]

    original = [r for r in env["index"].read(env["source"]) if r["doc_id"] == second]
    assert request(env, "PATCH", f"/documents/{second}", json={"enabled": False}).json()["code"] == 0
    assert not graph(env, "graph")["templates"] and graph(env, "graph")["stale"]
    env["encoder"].calls.clear()
    execute(env, "structure_graph")
    west = _check_publication(env, 6)
    assert len(set(west.values()) & set(repaired.values())) == 4
    assert sorted(text for batch in env["encoder"].calls for text in batch) == ["Planets", "Stars"]
    assert second not in json.dumps(graph(env, "graph"))
    assert request(env, "PATCH", f"/documents/{second}", json={"enabled": True}).json()["code"] == 0
    execute(env, "structure_graph")
    assert _check_publication(env, 6) == west
    # Recompilation supplies fresh records, with a renamed node and no old edge in just one template.
    key = env["templates"][0]["id"]
    for row in original:
        if row["compilation_template_ids"] == [key] and json.loads(row["content_with_weight"]).get("name") == "East":
            row["content_with_weight"] = json.dumps({"name": "North"})
    _insert_sources(env, [r for r in original if r["compilation_template_ids"] != [key] or r["knowledge_graph_kwd"] != "relation"])
    assert graph(env, "graph")["stale"]
    execute(env, "structure_graph")
    restored = _check_publication(env, 9)
    assert len(set(restored.values()) & set(west.values())) == 4
    planets = next(t for t in graph(env, "graph")["templates"] if t["template_id"] == key)
    assert {e["name"] for e in planets["entities"]} == {"Planets", "West", "North"}
    assert [(r["from"], r["to"]) for r in planets["relations"]] == [("West", "Planets")]

    # Document removal wins even if a rebuild has already staged its output.
    env["encoder"].version = "next"
    original_write = CompilationIndex.write
    removed = []

    def race(index: CompilationIndex, rows: list[Data]) -> list[Data]:
        staged = original_write(index, rows)
        if not removed:
            removed.append(request(env, "DELETE", "/documents", json={"ids": [second]}).json())
        return staged

    with monkeypatch.context() as patch:
        patch.setattr(CompilationIndex, "write", race)
        index_request(env, "POST", "structure_graph")
        consume(env)
    assert removed[0].get("data") == {"deleted": 1}, removed
    assert index_request(env, "GET", "structure_graph")["progress"] < 0
    assert all(second not in row["input_document_ids"] for row in _sql(env))
    assert not graph(env, "graph")["templates"]
    execute(env, "structure_graph")
    _check_publication(env, 6)
    assert second not in json.dumps(graph(env, "graph"))
    assert request(env, "DELETE", "/documents", json={"ids": [first]}).json()["data"] == {"deleted": 1}
    assert not _sql(env) and not _sql(env, "structure") and not parts(env)
    assert not graph(env, "graph")["templates"] and not _sql(env, "structure_gc")
    assert request(env, "POST", "/index", params={"type": "structure_graph"}).json()["code"] != 0


def test_structure_log_survives_loss_of_every_source(structures: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    env = structures
    deleted: list[Data] = []
    write = CompilationIndex.write

    def remove_sources(index: CompilationIndex, rows: list[Data]) -> list[Data]:
        staged = write(index, rows)
        if not deleted:
            deleted.append(request(env, "DELETE", "/documents", json={"ids": sorted(env["documents"])}).json())
        return staged

    with monkeypatch.context() as patch:
        patch.setattr(CompilationIndex, "write", remove_sources)
        task_id = index_request(env, "POST", "structure_graph")["task_id"]
        consume(env)
    assert deleted[0].get("data") == {"deleted": 2}
    task = index_request(env, "GET", "structure_graph")
    assert task["id"] == task_id and task["progress"] < 0
    assert not _sql(env) and not _sql(env, "structure") and not parts(env)
    with Session(env["engine"]) as db:
        kb = db.get_one(Knowledgebase, env["dataset"])
        assert kb.structure_graph_task_id == task_id
        assert not db.scalars(select(Document.id).where(Document.id.in_(env["documents"]))).all()
        log = db.scalars(select(PipelineOperationLog).where(PipelineOperationLog.kb_id == kb.id)).one()
        assert log.task_type == log.pipeline_title == STRUCTURE_TASKS["structure_graph"]
        assert log.document_id == GRAPH_RAPTOR_FAKE_DOC_ID and log.tenant_id == kb.tenant_id
        assert log.operation_status == TaskStatus.FAIL and log.progress == -1 and log.progress_msg
        assert log.parser_id == kb.parser_id and log.avatar == kb.avatar
        assert log.document_type == log.document_suffix == log.source_from == ""

        def replay(tenant: str, dataset: str) -> PipelineOperationLog | None:
            return PipelineOperationLogService.record_pipeline_operation(db, GRAPH_RAPTOR_FAKE_DOC_ID, "", STRUCTURE_TASKS["structure_graph"], task_id, structure_scope=(tenant, dataset))

        assert replay(uuid4().hex, kb.id) is None
        assert replay(kb.tenant_id, uuid4().hex) is None
        kb.structure_graph_task_id = uuid4().hex
        db.flush()
        assert replay(kb.tenant_id, kb.id) is None
        db.rollback()
    with Session(env["engine"]) as reader:
        assert reader.get_one(Knowledgebase, env["dataset"]).structure_graph_task_id == task_id
        assert len(reader.scalars(select(PipelineOperationLog.id).where(PipelineOperationLog.kb_id == env["dataset"])).all()) == 1


def test_batch_failures_rollback_and_cleanup_retry(structures: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    env = structures
    sample = env["index"].read([env["source"][0]])[0]
    extra = [{**sample, "id": uuid4().hex, "scope_kwd": "doc", "content_with_weight": json.dumps({"name": f"new-{i}"})} for i in range(260)]
    _insert_sources(env, extra)

    def fail() -> None:
        index_request(env, "POST", "structure_graph")
        consume(env)
        assert index_request(env, "GET", "structure_graph")["progress"] < 0

    with monkeypatch.context() as patch:
        patch.setattr(env["encoder"], "encode", lambda texts: ([[float("nan")] * 768 for _ in texts], 0))
        fail()
    assert not _sql(env) and not parts(env)
    original = CompilationIndex.write
    batches = []

    def fail_second(index: CompilationIndex, rows: list[Data]) -> list[Data]:
        batches.append(len(rows))
        if len(batches) == 2:
            raise RuntimeError("storage failure")
        return original(index, rows)

    with monkeypatch.context() as patch:
        patch.setattr(CompilationIndex, "write", fail_second)
        fail()
    assert len(batches) == 2 and not _sql(env) and not parts(env) and not _sql(env, "structure_gc")
    execute(env, "structure_graph")
    before = _check_publication(env, 270)
    assert max(map(len, env["encoder"].calls)) == 32
    assert sum(len(t["entities"]) for t in graph(env, "graph")["templates"]) == 266
    env["encoder"].version = "next"
    publish = jobs.publish

    def rollback(db: Session, kb: Knowledgebase, job: str, previous: dict[str, Data], manifests: list[Data]) -> None:
        publish(db, kb, job, previous, manifests)
        db.flush()
        raise RuntimeError("SQL publication failure")

    with monkeypatch.context() as patch:
        patch.setattr(jobs, "publish", rollback)
        fail()
    assert _check_publication(env, 270) == before and len(graph(env, "graph")["templates"]) == 2

    def unavailable(index: CompilationIndex, rows: list[Data]) -> None:
        raise RuntimeError("deferred cleanup")

    with monkeypatch.context() as patch:
        patch.setattr(CompilationIndex, "remove_verified", unavailable)
        execute(env, "structure_graph")
    assert {part for item in _sql(env, "structure_gc") for part in item["parts"]} == set(before.values())
    assert len(parts(env)) == 540 and len(_sql(env)) == 270
    env["encoder"].calls.clear()
    execute(env, "structure_graph")
    after = _check_publication(env, 270)
    assert not _sql(env, "structure_gc") and not env["encoder"].calls
    assert before.keys() == after.keys() and set(before.values()).isdisjoint(after.values())

    with Session(env["engine"]) as db:
        group = db.get_one(CompilationTemplateGroup, env["group_id"])
        group.templates = group.templates[1:]
        db.commit()
    remaining = graph(env, "graph")
    assert remaining["stale"] and [t["template_name"] for t in remaining["templates"]] == ["Stars"]
    execute(env, "structure_graph")
    _check_publication(env, 5)
    assert not env["encoder"].calls and not graph(env, "graph")["stale"]


def test_legacy_blob_is_readable_until_successful_rebuild(structures: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    env = structures
    key = env["templates"][0]["id"]
    with Session(env["engine"]) as db:
        kb = db.get_one(Knowledgebase, env["dataset"])
        manifests = jobs.source_rows(db, kb, "structure_graph")["knowledge_graph", key]
        legacy = merge_graph(env["index"].read(manifests))
        for entity in legacy["entities"]:
            entity["slug"] = f"legacy-{entity['name']}"
        for link in legacy["relations"]:
            link.update({"from": link["from"].upper(), "to": "legacy-planets"})
        (record,) = env["index"].write(
            [
                {
                    "id": uuid4().hex,
                    "doc_id": kb.id,
                    "compile_kwd": "dataset_graph",
                    "knowledge_graph_kwd": "dataset_graph",
                    "compilation_template_ids": [key],
                    "compilation_template_kind_kwd": "knowledge_graph",
                    "input_signature": jobs.signature(manifests),
                    "content_with_weight": json.dumps(legacy),
                }
            ]
        )
        record["input_document_ids"] = sorted(env["documents"])
        jobs.publish(db, kb, "structure_graph", {}, [record])
        db.commit()
    (old,) = graph(env, "graph")["templates"]
    assert {(e["from"], e["to"]) for e in old["relations"]} == {("West", "Planets"), ("East", "Planets")}
    with monkeypatch.context() as patch:
        patch.setattr(env["encoder"], "encode", lambda texts: ([[0.0] * 768 for _ in texts], 0))
        index_request(env, "POST", "structure_graph")
        consume(env)
        assert index_request(env, "GET", "structure_graph")["progress"] < 0
    assert graph(env, "graph")["templates"] == [old] and parts(env) == set(record["parts"])
    execute(env, "structure_graph")
    _check_publication(env, 10)
    assert len(graph(env, "graph")["templates"]) == 2 and set(record["parts"]).isdisjoint(parts(env))


def test_last_document_delete_keeps_failed_cleanup_claim_until_retry(structures: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    env = structures
    first, last = env["documents"]
    assert request(env, "DELETE", "/documents", json={"ids": [first]}).json()["data"] == {"deleted": 1}
    execute(env, "structure_graph")
    old = set(_check_publication(env, 6).values())
    attempts: list[set[str]] = []

    def unavailable(index: CompilationIndex, obsolete: list[Data]) -> None:
        attempts.append({part for item in obsolete for part in item["parts"]})
        raise RuntimeError("deferred physical removal")

    with monkeypatch.context() as patch:
        patch.setattr(CompilationIndex, "remove_verified", unavailable)
        assert request(env, "DELETE", "/documents", json={"ids": [last]}).json()["data"] == {"deleted": 1}
    assert attempts == [old]
    assert not _sql(env) and not _sql(env, "structure") and not graph(env, "graph")["templates"]
    assert parts(env) == old == {pk for r in _sql(env, "structure_gc") for pk in r["parts"]}
    for _ in range(2):
        index_request(env, "DELETE", "structure_graph")
        assert not parts(env) and not _sql(env, "structure_gc")


def test_alteration_counts_distinguish_live_bindings_and_published_products(structures: Data) -> None:
    env = structures
    url = "/artifacts/alteration"
    first, second = env["documents"]

    def drift(kind: str) -> Data:
        response = request(env, "GET", url, params={"kind": kind})
        assert response.status_code == 200 and response.headers["Cache-Control"] == "private, no-store", response.text
        return response.json()["data"]

    assert request(env, "GET", url, params={"kind": "session_graph"}).status_code == 400
    assert request(env, "GET", url, params={"kind": "graph"}, token="invalid").status_code in {401, 403}
    assert request({**env, "dataset": env["foreign"]}, "GET", url, params={"kind": "graph"}).status_code == 404
    with Session(env["engine"]) as db:
        group = db.get_one(CompilationTemplateGroup, env["group_id"])
        group.templates = [*group.templates, {"id": "pages", "kind": "page_index", "name": "Pages", "config": {}}]
        db.execute(update(Document).where(Document.kb_id == env["dataset"]).values(parser_config={"compilation_template_group_id": [group.id]}))
        db.add(
            CompilationRow(
                tenant_id=group.tenant_id, kb_id=env["dataset"], id="pages", doc_id=first, domain="structure", kind="page_index", payload={"id": "pages", "doc_id": first, "compile_kwd": "page_index"}
            )
        )
        db.commit()
    both = sorted(env["documents"])
    for kind in (" Graph ", "mindmap", "timeline"):
        assert drift(kind) == {"eligible_doc_ids": both, "involved_doc_ids": [], "newly_uploaded_doc_ids": both, "removed_doc_ids": [], "removed": 0, "newly_uploaded": 2}
    assert not drift("wiki")["eligible_doc_ids"]
    assert drift("tree")["newly_uploaded_doc_ids"] == [second]
    execute(env, "structure_graph")
    assert drift("graph") == {"eligible_doc_ids": both, "involved_doc_ids": both, "newly_uploaded_doc_ids": [], "removed_doc_ids": [], "removed": 0, "newly_uploaded": 0}
    assert not drift("timeline")["involved_doc_ids"]
    with Session(env["engine"]) as db:
        db.get_one(Document, first).parser_config = {}
        db.get_one(Document, second).status = "0"
        db.commit()
    assert drift("graph") == {"eligible_doc_ids": [], "involved_doc_ids": both, "newly_uploaded_doc_ids": [], "removed_doc_ids": [second], "removed": 1, "newly_uploaded": 0}


def test_dataset_graph_uses_only_current_document_previews_for_missing_templates(structures: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.services import structure_graph_service

    env = structures
    first, second = env["documents"]
    with Session(env["engine"]) as db:
        db.get_one(Document, first).parser_config = {"compilation_template_group_id": [env["group_id"]]}
        db.commit()
    previews = graph(env, "graph")["templates"]
    assert {item["template_name"] for item in previews} == {"Planets", "Stars"}
    assert all(item["document_preview"] for item in previews)
    assert first in json.dumps(previews) and second not in json.dumps(previews)

    execute(env, "structure_graph")
    assert all("document_preview" not in item for item in graph(env, "graph")["templates"])
    with Session(env["engine"]) as db:
        for row in db.scalars(select(CompilationRow).where(CompilationRow.kb_id == env["dataset"], CompilationRow.domain == jobs.DOMAIN)):
            if row.payload["compilation_template_ids"] == [env["templates"][1]["id"]]:
                db.delete(row)
        db.commit()
    result = {item["template_name"]: item for item in graph(env, "graph")["templates"]}
    assert set(result) == {"Planets", "Stars"}
    assert "document_preview" not in result["Planets"] and second in json.dumps(result["Planets"])
    assert result["Stars"]["document_preview"] and second not in json.dumps(result["Stars"])
    url = "/artifacts/structure"
    params = {"kind": "graph", "keywords": "STARS"}
    assert request(env, "GET", url, params=params).json()["data"]["templates"] == [result["Stars"]]
    display = structure_graph_service.display

    async def revoke(*args: Any, **kwargs: Any) -> list[Data]:
        result = await display(*args, **kwargs)
        with Session(env["engine"]) as db:
            db.get_one(Document, first).parser_config = {}
            db.commit()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(structure_graph_service, "display", revoke)
        assert request(env, "GET", url, params=params).status_code == 409
    assert request(env, "GET", url, params=params).json()["data"]["templates"] == []


def test_research_prefers_verified_dataset_graph_and_restricts_document_routes(structures: Data) -> None:
    from functools import partial
    from types import SimpleNamespace

    from api.db.services.dialog_service import _research_sources
    from common import settings
    from core.advanced_rag import RAGTools
    from core.advanced_rag.harness.tools.exploration import graph_explore
    from core.nlp.search import Dealer

    env = structures
    first, second = env["documents"]
    dataset, owner = env["dataset"], env["owners"][0]
    dialog = SimpleNamespace(kb_ids=[dataset], tenant_id=owner)
    index = env["index"]
    rows = [{**env["rows"]["dataset"][1], "id": "e-" + title, "doc_id": doc, "content_with_weight": "Planets " + title} for doc, title in [(first, "West"), (second, "East")]]
    assert not settings.docStoreConn.insert(rows, index.collection, dataset)

    class OutlineJudge:
        async def async_chat(self, system: str, messages: list[Data], params: Data, *, allow_tools: bool) -> str:
            assert not allow_tools and "Planets" in messages[0]["content"]
            return '{"is_sufficient":false}'

    def recall(docs: list[str] | None) -> set[tuple[str, str]]:
        with Session(env["engine"]) as db:
            bindings = _research_sources(db, dialog, 4)[dataset][1]
        assert len([item for item in bindings if item.get("scope_kwd") == "dataset"]) == 10
        lookup = partial(Dealer(settings.docStoreConn).retrieval, tenant_id=[owner], kb_ids=[dataset], kb_names=["search_" + dataset], doc_ids=docs, embd_mdl=None, filter_exp="", page=1, page_size=8)
        tools = RAGTools(OutlineJudge(), {}, lookup, reader_id=owner, compilation={dataset: bindings})
        result = asyncio.run(graph_explore(tools, "Planets"))
        return {(item["doc_id"], item["chunk_id"]) for item in result["chunks"]}

    try:
        execute(env, "structure_graph")
        assert recall(None) == {(first, "e-West"), (second, "e-East")}
        assert recall([first]) == {(first, "e-West")}
        assert not recall([])
        with Session(env["engine"]) as db:
            db.get_one(Document, second).status = "0"
            db.commit()
        with Session(env["engine"]) as db:
            current = _research_sources(db, dialog, 4)[dataset][1]
            assert all(row["doc_id"] == first and row.get("scope_kwd") != "dataset" for row in current)
    finally:
        env["reader"].delete(index.collection, ids=["e-West", "e-East"])
        assert not env["reader"].query(index.collection, filter='pk in ["e-West", "e-East"]', output_fields=["pk"], consistency_level="Strong")


def test_wiki_queue_trace_and_pause_do_not_reuse_the_retired_type(structures: Data) -> None:
    env = structures
    first = env["documents"][0]
    with Session(env["engine"]) as db:
        group = db.get_one(CompilationTemplateGroup, env["group_id"])
        group.templates = [{"id": uuid4().hex, "name": "Wiki", "kind": "wiki", "config": {"kind": "wiki"}}]
        group.scope = "dataset"
        db.get_one(Document, first).parser_config = {"compilation_template_group_id": [group.id]}
        db.commit()
    assert request(env, "POST", "/index", params={"type": "artifact"}).json()["code"] != 0
    assert request({**env, "dataset": env["foreign"]}, "POST", "/index", params={"type": "wiki"}).json()["code"] != 0
    assert not env["redis"].xlen(env["queue"])
    task = index_request(env, "POST", "wiki")["task_id"]
    assert index_request(env, "GET", "wiki")["id"] == task
    assert request(env, "POST", "/index", params={"type": "wiki"}).json()["code"] != 0
    [(_, payload)] = env["redis"].xrange(env["queue"])
    assert json.loads(payload[b"message"]) == {"id": task, "task_type": "wiki", "doc_id": GRAPH_RAPTOR_FAKE_DOC_ID, "doc_ids": [first], "compilation_dataset_id": env["dataset"]}
    with Session(env["engine"]) as db:
        assert db.get_one(Knowledgebase, env["dataset"]).wiki_task_id == task
        assert db.get_one(Task, task).task_type == "wiki"
    index_request(env, "DELETE", "wiki", task_id=task, wipe="false")
    assert index_request(env, "GET", "wiki")["progress"] < 0
    index_request(env, "DELETE", "wiki", task_id=task)
    with Session(env["engine"]) as db:
        assert not db.get_one(Knowledgebase, env["dataset"]).wiki_task_id
        assert db.get(Task, task) is None
        assert len(list(db.scalars(select(CompilationRow.id).where(CompilationRow.kb_id == env["dataset"], CompilationRow.domain == "structure")))) == 36
