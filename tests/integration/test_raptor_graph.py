"""Read RAPTOR projections through the production API and an independent Milvus client."""

from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from api.apps.restful_apis import compilation_api
from api.apps.services.dataset_api_service import delete_index
from api.db.db_models import CompilationRow, Knowledgebase, Task, UserTenant, get_async_db
from api.db.services import compilation_task_service
from api.db.services.compilation_service import detach_compilation, restore_compilation
from api.db.services.raptor_graph_service import refresh_raptor_graph
from api.db.services.task_service import GRAPH_RAPTOR_FAKE_DOC_ID
from api.utils.api_utils import async_current_tenant_id
from tests.support.raptor_migration import insert_raptor_source
from tests.support.raptor_migration import migration as migration
from tests.support.raptor_storage import raptor_storage as raptor_storage

Env = dict[str, Any]


def _refresh(env: Env, doc: str) -> None:
    refresh_raptor_graph(env["engine"], env["tenant"], env["dataset"], env["collection"], doc)


def _summary(env: Env, doc: str, text: str) -> str:
    identifier = uuid4().hex
    insert_raptor_source(
        env,
        {
            "id": identifier,
            "kb_id": env["dataset"],
            "doc_id": doc,
            "content_with_weight": text,
            "raptor_kwd": "raptor",
            "raptor_layer_int": 1,
            "extra": {"source_chunk_ids": [env["doc"] + "-1"]},
            "q_2_vec": [0.2, 0.8],
        },
    )
    _refresh(env, doc)
    return identifier


def _parts(env: Env, doc: str) -> set[str]:
    rows = env["reader"].query(
        collection_name=env["collection"],
        filter=f'kb_id == "{env["dataset"]}" && doc_id == "{doc}" && compile_kwd == "raptor_graph"',
        output_fields=["pk", "compile_tenant"],
        consistency_level="Strong",
    )
    assert all(row["compile_tenant"] == env["tenant"] for row in rows)
    return {row["pk"] for row in rows}


async def test_raptor_graph_permissions_order_and_delete(migration: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env = migration
    doc, dataset, tenant, fake = env["doc"], env["dataset"], env["tenant"], GRAPH_RAPTOR_FAKE_DOC_ID
    viewer, task = uuid4().hex, uuid4().hex
    text = "摘要 " * 5600
    summary = _summary(env, doc, text)
    _summary(env, fake, "dataset summary")
    parts = _parts(env, doc)
    assert len(parts) > 1
    monkeypatch.setattr(compilation_task_service, "has_canceled", lambda _: False)
    with Session(env["engine"]) as db:
        kb = db.get(Knowledgebase, dataset)
        kb.permission = "team"
        for user, role in ((tenant, "owner"), (viewer, "normal")):
            db.add(UserTenant(id=uuid4().hex, tenant_id=tenant, user_id=user, role=role, invited_by=tenant))
        db.add(Task(id=task, doc_id=doc))
        db.commit()
        # Replace this document's template output after the independent RAPTOR generation.
        template = {
            "id": uuid4().hex,
            "doc_id": doc,
            "compile_kwd": "tree",
            "knowledge_graph_kwd": "graph",
            "compilation_template_kind_kwd": "tree",
            "compilation_template_ids": ["tree1"],
            "template_name": "Document tree",
            "content_with_weight": '{"entities":[{"id":"root"}],"relations":[]}',
        }
        compilation_task_service.publish(db, {"id": task, "doc_id": doc, "kb_id": dataset, "tenant_id": tenant}, "structure", [template], [{"id": doc, "templates": []}])
        assert not delete_index(db, viewer, dataset, "raptor", wipe=True)[0]
        retired = detach_compilation(db, tenant, dataset, doc)
        assert {r["domain"] for r in retired} == {"structure", "raptor"}
        assert {r["doc_id"] for r in retired} == {doc}
        restore_compilation(db, kb, doc, retired)
        db.commit()
    with Session(env["engine"]) as db:
        manifest = db.scalar(select(CompilationRow.payload).where(CompilationRow.kb_id == dataset, CompilationRow.doc_id == doc, CompilationRow.domain == "raptor"))
        assert set(manifest["parts"]) == parts and "content_with_weight" not in manifest

    app = FastAPI()
    app.include_router(compilation_api.router, prefix="/api/v1")
    engine = create_async_engine(env["engine"].url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def session() -> AsyncIterator[AsyncSession]:
        async with sessions() as db:
            yield db

    actor = uuid4().hex
    app.dependency_overrides[async_current_tenant_id] = lambda: actor
    app.dependency_overrides[get_async_db] = session
    base = f"/api/v1/datasets/{dataset}/documents/"
    url = base + doc + "/structure/graph"
    aggregate = base + fake + "/structure/graph"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for endpoint in (url, aggregate):
                assert (await client.get(endpoint)).status_code == 404
                assert (await client.delete(endpoint + "?template_id=raptor")).status_code == 404
            actor = viewer
            graph, raptor = (await client.get(url)).json()["data"]["templates"]
            assert graph["template_id"] == "tree1"
            assert (raptor["template_id"], raptor["kind"], raptor["template_name"]) == ("raptor", "raptor", "RAPTOR Summary")
            (node,) = raptor["entities"]
            assert node["description"] == text and node["source_chunk_ids"] == [doc + "-1"]
            assert (await client.delete(url + "?template_id=raptor")).status_code == 404
            assert (await client.delete(aggregate + "?template_id=raptor")).status_code == 404
            actor = tenant
            unknown = base + uuid4().hex + "/structure/graph"
            assert (await client.get(unknown)).status_code == 404
            assert (await client.delete(unknown + "?template_id=raptor")).status_code == 404
            assert (await client.delete(aggregate + "?template_id=tree1")).status_code == 404
            assert (await client.delete(url + "?template_id=raptor")).json()["data"]["deleted"] == 1
            assert (await client.get(url)).json()["data"]["templates"] == [graph]
            assert not _parts(env, doc)
            (dataset_graph,) = (await client.get(aggregate)).json()["data"]["templates"]
            assert dataset_graph["entities"][0]["description"] == "dataset summary"
            assert (await client.request("DELETE", aggregate, json={"template_id": "raptor"})).json()["data"]["deleted"] == 1
            assert not _parts(env, fake)
            assert (await client.get(aggregate)).json()["data"]["templates"] == []
    finally:
        await engine.dispose()

    hits = env["reader"].search(
        collection_name=env["collection"],
        data=[[0.2, 0.8]],
        anns_field="q_2_vec",
        filter=f'kb_id == "{dataset}" && doc_id == "{doc}" && raptor_kwd == "raptor"',
        limit=1,
        consistency_level="Strong",
    )
    assert hits[0][0]["pk"] == summary
    env["record"]["readbacks"].append({"document": doc, "graph_parts": sorted(parts), "summary_hit_after_graph_delete": summary})
    env["save"]()


def test_refresh_replaces_compensates_and_clears_graph_generations(migration: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env = migration
    doc, tenant, dataset, fake = env["doc"], env["tenant"], env["dataset"], GRAPH_RAPTOR_FAKE_DOC_ID
    summary = _summary(env, doc, "first")
    _summary(env, fake, "dataset")
    first = _parts(env, doc)
    assert first

    def failed_commit(db: Session) -> None:
        raise RuntimeError("manifest commit failed")

    with monkeypatch.context() as fault:
        fault.setattr(Session, "commit", failed_commit)
        with pytest.raises(RuntimeError, match="manifest commit failed"):
            _refresh(env, doc)
    assert _parts(env, doc) == first
    _refresh(env, doc)
    assert _parts(env, doc) and first.isdisjoint(_parts(env, doc))
    env["reader"].delete(collection_name=env["collection"], ids=[summary])
    _refresh(env, doc)
    assert not _parts(env, doc) and _parts(env, fake)

    with Session(env["engine"]) as db:
        db.add(UserTenant(id=uuid4().hex, tenant_id=tenant, user_id=tenant, role="owner", invited_by=tenant))
        db.commit()
        assert delete_index(db, tenant, dataset, "raptor", wipe=False)[0]
        assert _parts(env, fake)
        assert delete_index(db, tenant, dataset, "raptor", wipe=True)[0]
    _refresh(env, fake)
    assert not _parts(env, fake)
    with Session(env["engine"]) as db:
        assert db.scalar(select(CompilationRow.id).where(CompilationRow.kb_id == dataset, CompilationRow.domain == "raptor")) is None
