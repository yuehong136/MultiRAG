"""Navigation retires with its source, even when an ancestor represents multiple documents."""

from typing import Any

import pytest
from sqlalchemy import delete
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, Knowledgebase
from common import settings
from core.advanced_rag.knowlege_compile.dataset_nav import _make_nav_cluster_row, _make_nav_doc_row
from core.utils.compilation_index import CompilationIndex
from core.utils.redis_conn import REDIS_CONN
from tests.support.compiled_navigation import publish_navigation, published_navigation
from tests.support.dataset_search_http import request
from tests.support.document_ingest import index_snapshot, post, source
from tests.support.document_ingest import ingest_api as ingest_api
from tests.support.document_parse_retirement import parse_api as parse_api
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api

Data = dict[str, Any]


@pytest.mark.parametrize("operation", ["rerun", "clear", "disable", "delete"])
def test_document_change_retires_navigation_with_its_ancestors(ingest_api: Data, monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    env = ingest_api
    tenant, kb, doc, survivor = env["owners"][0], env["kb"], env["b"], env["c"]
    with Session(env["engine"]) as db:
        index = CompilationIndex(tenant, kb, db.get_one(Knowledgebase, kb).name)
    assert index.collection == env["collection"]
    assert not settings.docStoreConn.insert([source(env, survivor)], env["collection"], kb)
    vector = [0.1] * 768
    tree = [
        _make_nav_cluster_row(kb, "root-1", "private apple", "root", 0, [doc, survivor], vector),
        _make_nav_cluster_row(kb, "dependent", "apple", "root-1", 1, [doc], vector),
        _make_nav_doc_row(kb, doc, "apple", "dependent", 2, vector),
        _make_nav_doc_row(kb, survivor, "pear", "root-1", 1, vector),
    ]
    env = {**env, "dataset": kb, "index": index, "tree": tree}

    def check(expected: list[Data]) -> Data:
        manifest = published_navigation(env)
        assert {r["id"] for r in manifest} == {r["id"] for r in expected}
        assert {r["pk"] for r in index_snapshot(env) if r.get("compile_kwd") == "dataset_nav"} == {p for r in expected for p in r["parts"]}
        response = request(env, "GET", "/navigation")
        assert response.status_code == 200, response.text
        return response.json()["data"]

    try:
        original = publish_navigation(env)
        initial = check(original)
        assert initial["total"] == 1 and initial["doc_count"] == 2
        assert [row["name"] for row in initial["items"]] == ["root-1"]
        children = request(env, "GET", "/navigation/root-1/children").json()["data"]
        assert children["total"] == 2 and {r.get("doc_id") or r["name"] for r in children["items"]} == {"dependent", survivor}
        assert [r["doc_id"] for r in request(env, "GET", "/navigation/dependent/children").json()["data"]["items"]] == [doc]
        if operation == "rerun":
            with monkeypatch.context() as patch:
                patch.setattr(REDIS_CONN.REDIS, "xadd", lambda *args, **kwargs: False)
                assert post(env, [doc])["code"] == 500
            assert check(original) == initial
            assert post(env, [doc])["code"] == 0
        elif operation == "clear":
            assert post(env, [doc], 0, delete=True)["code"] == 0
            assert post(env, [doc], 0, delete=True)["code"] == 0
        elif operation == "disable":
            assert request(env, "PATCH", f"/documents/{doc}", json={"enabled": False}).json()["code"] == 0
        else:
            response = request(env, "DELETE", "/documents", json={"ids": [doc]})
            assert response.status_code == 200 and response.json()["code"] == 0, response.text
            assert response.json()["data"] == {"deleted": 1}
            assert f"multirag:file-folder:{tenant}" in env["ingest_manifest"]["advisory_locks"]
        result = check(original[-1:])
        assert result["total"] == 0 and result["doc_count"] == 1 and [r["doc_id"] for r in result["items"]] == [survivor]
        assert "apple" not in str(result) and result["items"][0]["parent_kwd"] == "root"
    finally:
        with Session(env["engine"]) as db:
            db.execute(delete(CompilationRow).where(CompilationRow.tenant_id == tenant, CompilationRow.kb_id == kb))
            db.commit()
        assert not published_navigation(env)
