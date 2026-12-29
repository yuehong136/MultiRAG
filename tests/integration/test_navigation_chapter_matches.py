"""Published chapter search with independent PostgreSQL and Milvus mutations."""

import asyncio
import json
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import delete, update
from sqlalchemy.orm import Session

from api.db import db_models
from api.db.db_models import CompilationRow, Document, Knowledgebase
from api.db.services.compiled_navigation_service import navigation_chapter_matches, revision_of
from api.db.services.file_commit_service import CommitError
from core.utils.compilation_index import CompilationIndex
from tests.support.compiled_navigation import compiled_navigation as compiled_navigation
from tests.support.dataset_search_http import search_api as search_api
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api

Data = dict[str, Any]


def test_navigation_chapters_require_live_document_and_publication(compiled_navigation: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    env = compiled_navigation
    tenant, foreign = env["owners"]
    kb_id, first, second = env["dataset"], env["doc"], env["docs"][1]
    index: CompilationIndex = env["index"]
    revision = revision_of(env["published"])
    entity = {"name": "Overview", "description": "开花 season"}
    graph = {"entities": [entity, {"name": "Fruit", "description": "开花 season"}, {"name": "Other", "description": "Autumn"}], "relations": []}

    def row(doc: str, role: str, template: str, payload: Data, *, scope: str = "doc") -> Data:
        return {
            "id": uuid4().hex,
            "kb_id": kb_id,
            "doc_id": doc,
            "scope_kwd": scope,
            "compile_kwd": "page_index",
            "compilation_template_ids": [template],
            "knowledge_graph_kwd": role,
            "content_with_weight": json.dumps(payload, ensure_ascii=False),
        }

    manifests = index.write(
        [
            row(first, "graph", "pages", graph),
            row(first, "entity", "pages", entity),
            row(first, "entity", "other", {"name": "Hidden", "description": "开花"}, scope="dataset"),
            row(second, "entity", "pages", {"name": "Second", "description": "开花"}),
        ]
    )
    ids = [r["id"] for r in manifests]
    try:
        with Session(env["engine"]) as db:
            db.add_all([CompilationRow(id=m["id"], kb_id=kb_id, tenant_id=tenant, doc_id=m["doc_id"], domain="structure", kind=m["compile_kwd"], payload=m) for m in manifests])
            db.commit()

        async def matches(doc_ids: set[str], keywords: str, *, actor: str = tenant, version: str = revision) -> dict[str, list[str]]:
            assert db_models.async_session_factory
            async with db_models.async_session_factory() as db:
                kb = await db.get_one(Knowledgebase, kb_id)
                return await navigation_chapter_matches(db, kb, actor, doc_ids, keywords, revision=version)

        assert asyncio.run(matches({first}, "  开花 ")) == {first: ["overview", "fruit"]}
        assert asyncio.run(matches({second}, "SEConD")) == {second: ["second"]}
        original = CompilationIndex.read

        def unavailable(_index: CompilationIndex, _manifests: list[Data]) -> list[Data]:
            raise KeyError("physical publication absent")

        monkeypatch.setattr(CompilationIndex, "read", unavailable)
        assert asyncio.run(matches(set(), "开花")) == {}
        assert asyncio.run(matches({first}, "  ")) == {}
        for actor, version, status in [(foreign, revision, 409), (tenant, "expired", 409), (tenant, revision, 503)]:
            with pytest.raises(CommitError) as failed:
                asyncio.run(matches({first}, "开花", actor=actor, version=version))
            assert failed.value.status == status

        def revoke(index: CompilationIndex, current: list[Data]) -> list[Data]:
            rows = original(index, current)
            with Session(env["engine"]) as db:
                db.execute(update(Document).where(Document.id == second).values(status="0"))
                db.commit()
            return rows

        monkeypatch.setattr(CompilationIndex, "read", revoke)
        with pytest.raises(CommitError) as failed:
            asyncio.run(matches({first, second}, "开花"))
        assert failed.value.status == 409
    finally:
        with Session(env["engine"]) as db:
            db.execute(delete(CompilationRow).where(CompilationRow.id.in_(ids)))
            db.execute(update(Document).where(Document.id == second).values(status="1"))
            db.commit()
        index.remove(manifests)
