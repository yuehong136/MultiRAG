"""Read back the live Wiki edits, independent revisions and the published Milvus snapshot."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import Session

from api.apps.restful_apis import compilation_api as api
from api.db.db_models import CompilationRow, CompilationTemplateGroup, CompilationVersion, Document, Knowledgebase, Task, UserTenant
from api.db.joint_services import tenant_model_service
from api.db.services import compilation_task_service as tasks
from common import settings
from core.advanced_rag.knowlege_compile import wiki
from core.nlp import search
from core.svr import knowledge_compilation as worker
from core.utils.compilation_index import CompilationIndex
from tests.support.raptor_storage import raptor_storage as raptor_storage

Row = dict[str, Any]


class Embedding:
    def encode(self, texts: list[str]) -> tuple[list[list[float]], int]:
        return [[0.0, 1.0] if "reviewed" in text else [1.0, 0.0] for text in texts], len(texts)


async def test_worker_retains_only_unchanged_reviewed_articles(raptor_storage: Row, monkeypatch: pytest.MonkeyPatch) -> None:
    env = raptor_storage
    tenant, dataset, group, template, mars, pluto, first, second = (uuid4().hex for _ in range(8))
    model = SimpleNamespace(max_length=8192, async_chat=AsyncMock(return_value="# Article\n\nGenerated."))
    queue = Mock(return_value=True)
    calls = []

    async def extract(system: str, prompt: str, *args: Any, **kwargs: Any) -> Row:
        assert system == wiki.WIKI_MAP_SYSTEM
        name = "Mars" if "Mars" in prompt else "Pluto"
        calls.append(name)
        return {"concepts": [{"term": name, "source_chunk_id": "C1"}], "topics": ["Solar"]}

    monkeypatch.setattr(wiki, "gen_json", extract)
    monkeypatch.setattr(tasks.REDIS_CONN, "queue_product", queue)
    monkeypatch.setattr(tasks, "has_canceled", lambda _: False)
    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    monkeypatch.setattr(search, "index_name_one", lambda *_: env["collection"])
    monkeypatch.setattr(search, "db_connection", lambda: Session(env["engine"]))
    monkeypatch.setitem(vars(settings), "docStoreConn", env["store"])
    monkeypatch.setitem(vars(settings), "retriever", search.Dealer(env["store"]))
    for service in (worker, tenant_model_service):
        monkeypatch.setattr(service, "build_named_bundle_async", AsyncMock(return_value=Embedding()))
    monkeypatch.setattr(worker, "build_default_bundle_async", AsyncMock(return_value=model))

    with Session(env["engine"]) as db:
        db.add(Knowledgebase(id=dataset, tenant_id=tenant, created_by=tenant, name="Planets", embd_id="controlled"))
        db.add(UserTenant(id=uuid4().hex, user_id=tenant, tenant_id=tenant, role="owner", invited_by=tenant))
        db.add(CompilationTemplateGroup(id=group, tenant_id=tenant, name="Reference", scope="dataset", templates=[{"name": "Index", "kind": "wiki", "id": template, "config": {}}]))
        db.commit()

    def insert(doc: str, chunk: str, name: str) -> None:
        with Session(env["engine"]) as db:
            db.add(Document(id=doc, kb_id=dataset, name=name + ".txt", type="txt", parser_id="naive", parser_config={"compilation_template_group_id": [group]}, created_by=tenant, run="3"))
            db.commit()
        source = {"id": chunk, "kb_id": dataset, "doc_id": doc, "content_with_weight": name + " has a moon.", "available_int": 1, "q_2_vec": [1.0, 0.0], "extra": {}}
        assert not env["store"].insert([source], env["collection"], dataset)

    def enable(doc: str, active: bool) -> None:
        with Session(env["engine"]) as db:
            row = db.get(Document, doc)
            assert row is not None
            row.status = "1" if active else "0"
            db.commit()

    async def run() -> None:
        with Session(env["engine"]) as db:
            kb = db.get(Knowledgebase, dataset)
            assert kb is not None and tasks.queue_compilation(db, kb, tenant, "wiki")[0]
            work = queue.call_args.kwargs["message"]
            assert tasks.admit_compilation(db, work)
            try:
                await worker.run_compilation(db, {**work, "kb_id": dataset, "tenant_id": tenant, "language": "en"}, "wiki")
            except BaseException:
                db.rollback()
                job = db.get(Task, work["id"])
                assert job is not None
                job.progress = -1
                db.commit()
                raise
            job = db.get(Task, work["id"])
            assert job is not None
            job.progress = 1
            db.commit()

    index = CompilationIndex(tenant, dataset, "Planets")

    def visible() -> dict[str, Row]:
        with Session(env["engine"]) as db:
            rows: list[Row] = list(db.scalars(select(CompilationRow.payload).where(CompilationRow.kb_id == dataset, CompilationRow.kind == "wiki_page")))
        return {r["slug_kwd"]: r for r in index.read(rows)}

    def revisions(identifier: str) -> list[str]:
        with Session(env["engine"]) as db:
            return sorted(db.scalars(select(CompilationVersion.id).where(CompilationVersion.kb_id == dataset, CompilationVersion.file_id == identifier)))

    insert(mars, first, "Mars")
    await run()
    assert calls == ["Mars"]
    sessions = create_async_engine(env["engine"].url)
    try:
        async with AsyncSession(sessions, expire_on_commit=False) as session:
            kb = await api.write(dataset, tenant, session)
            result = await api.edit_artifact(session, kb, tenant, "concept", "mars", api.PageEdit(content_md="Independently reviewed.", title="Proofread"))
            assert result["data"]["content_md_rendered"] == "Independently reviewed."
        old = visible()["concept/mars"]
        commits = revisions(old["id"])
        assert len(commits) == 2 and old["manual_edit"] and list(old["q_2_vec"]) == [0.0, 1.0]
        insert(pluto, second, "Pluto")
        with monkeypatch.context() as interrupted:
            interrupted.setattr(model, "async_chat", AsyncMock(return_value="**ERROR** refused"))
            with pytest.raises(ValueError, match="model error"):
                await run()
        assert calls == ["Mars", "Pluto"] and visible() == {"concept/mars": old}
        await run()
        assert calls == ["Mars", "Pluto", "Pluto"]
        assert set(visible()) == {"concept/mars", "concept/pluto"}
        assert visible()["concept/mars"]["source_chunk_ids"] == [first]
        assert revisions(old["id"]) == commits
        async with AsyncSession(sessions, expire_on_commit=False) as session:
            kb = await api.read(dataset, tenant, session)
            article = await api.artifact(session, kb, tenant, Response(), "concept", "mars")
            assert article["data"]["content_md_rendered"] == "Independently reviewed."
            assert article["data"]["source_doc_ids"] == [mars]
        enable(pluto, False)
        await run()
        (remaining,) = visible().values()
        assert remaining["id"] == old["id"] and list(remaining["q_2_vec"]) == [0.0, 1.0]
        assert calls == ["Mars", "Pluto", "Pluto"] and revisions(old["id"]) == commits
        enable(pluto, True)
        await run()
        assert calls[-1] == "Pluto" and len(calls) == 4
        assert set(visible()) == {"concept/mars", "concept/pluto"}
        enable(mars, False)
        await run()
        assert set(visible()) == {"concept/pluto"} and revisions(old["id"]) == commits
        assert len(calls) == 4
    finally:
        await sessions.dispose()
