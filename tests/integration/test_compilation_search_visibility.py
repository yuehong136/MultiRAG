"""Authenticated compilation search must not return a withdrawn publication."""

from typing import Any

import pytest
from sqlalchemy import delete, update
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, Document
from api.db.joint_services import tenant_model_service
from core.utils.compilation_index import CompilationIndex
from tests.support.compiled_navigation import compiled_navigation as compiled_navigation
from tests.support.dataset_search_http import request
from tests.support.dataset_search_http import search_api as search_api
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api

Data = dict[str, Any]


def test_search_validates_visible_publication_after_external_reads(compiled_navigation: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    env = compiled_navigation
    tenant = env["owners"][0]
    doc = env["doc"]
    calls = []

    class Embedding:
        def encode_queries(self, query: str) -> tuple[list[float], int]:
            calls.append(query)
            return [1.0] + [0.0] * 767, 1

    async def model(owner: str, *args: Any, **kwargs: Any) -> Embedding:
        assert owner == tenant
        return Embedding()

    monkeypatch.setattr(tenant_model_service, "build_named_bundle_async", model)
    monkeypatch.setattr(tenant_model_service, "build_default_bundle_async", model)
    route = "/compilation/search"
    params = {"q": " Apple ", "limit": 1}
    assert request(env, "GET", route, token="invalid", params=params).status_code in {401, 403}
    assert not calls
    response = request(env, "GET", route, params=params)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "private, no-store", response.text
    [item] = response.json()["data"]["items"]
    assert item["compile_kwd"] == "dataset_nav" and item["doc_id"] == doc and item["content"] == "Apple season"
    assert calls == ["Apple"]
    original = CompilationIndex.read

    def stale(index: CompilationIndex, manifests: list[Data]) -> list[Data]:
        rows = original(index, manifests)
        with Session(env["engine"]) as db:
            db.execute(update(Document).where(Document.id == doc).values(status="0"))
            db.commit()
        return rows

    monkeypatch.setattr(CompilationIndex, "read", stale)
    try:
        response = request(env, "GET", route, params=params)
        assert response.status_code == 409 and "Apple season" not in response.text, response.text
    finally:
        with Session(env["engine"]) as db:
            db.execute(update(Document).where(Document.id == doc).values(status="1"))
            db.commit()

    def withdrawn(index: CompilationIndex, manifests: list[Data]) -> list[Data]:
        rows = original(index, manifests)
        with Session(env["engine"]) as db:
            db.execute(delete(CompilationRow).where(CompilationRow.id == manifests[0]["id"]))
            db.commit()
        return rows

    monkeypatch.setattr(CompilationIndex, "read", withdrawn)
    response = request(env, "GET", route, params=params)
    assert response.status_code == 409 and "Apple season" not in response.text, response.text
    monkeypatch.setattr(CompilationIndex, "read", original)
    response = request(env, "GET", route, params=params)
    assert response.status_code == 200 and "Apple season" not in response.text, response.text
