"""Exercise source deletion, compensation and physical retirement against committed SQL and Milvus."""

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
from api.db.db_models import CompilationRow, Document, Knowledgebase, UserTenant, get_async_db
from api.db.services import wiki_sources
from api.db.services.compilation_service import detach_compilation, restore_compilation
from api.db.services.document_service import DocumentService
from api.utils.api_utils import async_current_tenant_id
from common import settings
from core.nlp import search
from core.utils.compilation_index import CompilationIndex
from tests.support.raptor_storage import raptor_storage as raptor_storage

Data = dict[str, Any]


async def test_delete_one_source_preserves_shared_pages_and_recovers_cleanup(raptor_storage: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    env = raptor_storage
    tenant, dataset, first, second = (uuid4().hex for _ in range(4))
    first_chunk = "one's 渔船"
    second_chunk = "another's 船"
    monkeypatch.setattr(search, "index_name_one", lambda *args: env["collection"])
    monkeypatch.setitem(vars(settings), "docStoreConn", env["store"])
    index = CompilationIndex(tenant, dataset, "Harbor")

    def page(name: str, owners: list[str], chunks: list[str]) -> Data:
        return {
            "id": name,
            "compile_kwd": "wiki_page",
            "doc_id": dataset,
            "slug_kwd": f"concept/{name}",
            "page_type_kwd": "concept",
            "title_kwd": name,
            "topic_kwd": "Nautical",
            "content_with_weight": "帆" * 20000,
            "source_doc_ids": owners,
            "source_chunk_ids": chunks,
            "outlinks_kwd": ["concept/first", "concept/second", "concept/shared"],
            "outlinks_int": 3,
            "input_signature": "published",
            "q_2_vec": [0.0, 1.0],
        }

    rows: list[Data] = [
        page("first", [first], [first_chunk]),
        page("second", [second], [second_chunk]),
        page("shared", [first, second], [first_chunk, second_chunk]),
        {"id": "map-a", "compile_kwd": "wiki_map_extract", "doc_id": first, "source_chunk_ids": [first_chunk]},
        {"id": "map-b", "compile_kwd": "wiki_map_extract", "doc_id": second, "source_chunk_ids": [second_chunk]},
        {"id": "plan", "compile_kwd": "wiki_compilation_plan", "doc_id": dataset},
        {"id": "reduce", "compile_kwd": "wiki_reduce_result", "doc_id": dataset},
        {"id": "draft", "compile_kwd": "wiki_page_draft", "doc_id": dataset, "wiki_slug_kwd": "concept/shared"},
        {"id": "topic", "compile_kwd": "wiki_page_topic", "doc_id": dataset, "topic_kwd": "Nautical"},
    ]
    wiki_sources.stamp(rows, {first, second})
    manifests = {entry["id"]: entry for entry in index.write(rows)}
    manifests["plan"]["input_document_ids"] = [first, second]
    # An unowned historical page must stay unowned. A large SQL-only legacy
    # map set also exercises a source outside the first API page.
    historic = page("orphan", [], [])
    del historic["source_doc_ids"]
    manifests["orphan"] = historic
    for number in range(1005):
        key = f"legacy-map-{number}"
        manifests[key] = {"id": key, "compile_kwd": "wiki_map_extract", "doc_id": first, "source_chunk_ids": [key]}
    with Session(env["engine"]) as db:
        db.add(Knowledgebase(id=dataset, tenant_id=tenant, created_by=tenant, name="Harbor", embd_id="controlled", doc_num=2))
        db.add(UserTenant(id=uuid4().hex, user_id=tenant, tenant_id=tenant, role="owner", invited_by=tenant))
        db.add_all(Document(id=key, kb_id=dataset, name=key + ".txt", created_by=tenant, type="txt", parser_id="naive", run="3", status="1") for key in (first, second))
        db.flush()
        db.add_all(CompilationRow(tenant_id=tenant, kb_id=dataset, domain="wiki", id=key, doc_id=value["doc_id"], kind=value["compile_kwd"], payload=value) for key, value in manifests.items())
        db.add(CompilationRow(tenant_id=tenant, kb_id=dataset, domain="skill", id="unrelated", doc_id=dataset, kind="skill_all", payload={"id": "unrelated", "input_document_ids": ["elsewhere"]}))
        db.commit()

    def committed(domain: str = "wiki") -> dict[str, Data]:
        with Session(env["engine"]) as db:
            return dict(
                db.execute(select(CompilationRow.id, CompilationRow.payload).where(CompilationRow.tenant_id == tenant, CompilationRow.kb_id == dataset, CompilationRow.domain == domain)).tuples().all()
            )

    def parts() -> set[str]:
        return {row["pk"] for row in env["reader"].query(env["collection"], filter=f'kb_id == "{dataset}"', output_fields=["pk"], consistency_level="Strong")}

    assert len(manifests["shared"]["parts"]) > 1
    with Session(env["engine"]) as db:
        assert detach_compilation(db, uuid4().hex, dataset, first) == []
        retired = detach_compilation(db, tenant, dataset, first)
        db.commit()
        assert set(committed()) == {"second", "shared", "map-b", "reduce", "plan", "topic", "draft", "orphan"}
        restore_compilation(db, db.get(Knowledgebase, dataset), first, retired)
        db.commit()
        assert committed() == manifests
        # Failed source transaction rolls back all projections with it.
        with monkeypatch.context() as fault:

            def reject(*_args: Any, **_kwargs: Any) -> bool:
                raise RuntimeError("reject staging")

            fault.setattr(wiki_sources, "stage", reject)
            with pytest.raises(RuntimeError, match="reject staging"):
                DocumentService._delete_document_db_state(db, first)
        assert committed() == manifests
        assert db.get(Document, first)
        db.rollback()
        snapshot = DocumentService._delete_document_db_state(db, first)
        assert snapshot and snapshot.wiki_cleanup and not snapshot.compiled
        assert not db.get(Document, first)
        db.rollback()
        pending = committed(wiki_sources.RETIRED)
        assert len(pending) == 1
        keys = set(manifests["first"]["parts"] + manifests["map-a"]["parts"])
        assert set(next(iter(pending.values()))["parts"]) == keys
        assert keys.issubset(parts())
        with monkeypatch.context() as fault:

            def partial(items: list[Data]) -> None:
                index.remove([{"parts": items[0]["parts"][:1]}])
                raise RuntimeError("verify failed")

            fault.setattr(index, "remove_verified", partial)
            with pytest.raises(RuntimeError, match="verify failed"):
                wiki_sources.drain(db, index)
        assert committed(wiki_sources.RETIRED) == pending
        wiki_sources.drain(db, index)
        assert not committed(wiki_sources.RETIRED)
        assert not keys.intersection(parts())
    remaining = committed()
    assert remaining["second"] == manifests["second"]
    assert remaining["orphan"] == historic
    assert remaining["plan"]["input_document_ids"] == [second]
    assert set(committed("skill")) == {"unrelated"}
    for item in index.read([remaining[key] for key in ("shared", "draft", "topic", "plan", "reduce")]):
        assert item["source_doc_ids"] == [second]
        assert not item["input_signature"]
        assert first_chunk not in item["source_chunk_ids"]
    assert {key for record in remaining.values() for key in record.get("parts", [])} == parts()

    app = FastAPI()
    app.include_router(compilation_api.router, prefix="/api/v1")
    engine = create_async_engine(env["engine"].url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def session() -> AsyncIterator[AsyncSession]:
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_async_db] = session
    app.dependency_overrides[async_current_tenant_id] = lambda: tenant
    base = f"/api/v1/datasets/{dataset}/artifacts"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get(base + "/concept/first")).status_code == 404
            assert (await client.get(base + "/concept/concept/shared")).status_code == 404
            response = await client.get(base + "/concept/shared")
            assert response.status_code == 200
            result = response.json()["data"]
            assert result["slug"] == "shared" and result["page_type"] == "concept"
            assert result["source_doc_ids"] == [second] and result["source_chunk_ids"] == [second_chunk]
            graph = (await client.get(base + "/graph")).json()["data"]
            assert {"from": "shared", "to": "second", "from_type": "concept", "to_type": "concept"} in graph["relations"]
            assert all("first" not in edge.values() and edge["from"] != edge["to"] for edge in graph["relations"])
            with Session(env["engine"]) as db:
                undo = detach_compilation(db, tenant, dataset, second)
                db.commit()
                # A competing publication or manual edit wins over compensation.
                changed = db.get(CompilationRow, (tenant, dataset, "orphan"))
                changed.payload = {**historic, "manual_edit": True}
                db.commit()
                restore_compilation(db, db.get(Knowledgebase, dataset), second, undo)
                db.commit()
                assert set(committed()) == {"orphan"} and committed()["orphan"]["manual_edit"]
                assert wiki_sources.stage(db, tenant, dataset, [r["payload"] for r in undo])
                db.commit()
            with monkeypatch.context() as fault:

                def fail(self: CompilationIndex, items: list[Data]) -> None:
                    raise RuntimeError("cleanup unavailable")

                fault.setattr(CompilationIndex, "remove_verified", fail)
                assert (await client.delete(base)).status_code == 503
            assert committed(wiki_sources.RETIRED)
            assert not committed()
            assert (await client.delete(base)).status_code == 200
            assert not parts() and not committed(wiki_sources.RETIRED)
            assert set(committed("skill")) == {"unrelated"}
    finally:
        await engine.dispose()
