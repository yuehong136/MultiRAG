"""Production document management and pagerank via authenticated HTTP."""

from __future__ import annotations

import os
import sys
from typing import Any
from uuid import uuid4

import psycopg
import pytest

from api.apps.services import dataset_api_service
from common import resources, settings
from common.constants import PAGERANK_FLD
from core.nlp import search
from core.nlp.search import Dealer, index_name, index_name_one
from tests.support.dataset_contract_http import api, stored
from tests.support.dataset_contract_http import contracts as contracts
from tests.support.dataset_management_http import management_api as management_api
from tests.support.dataset_management_http import request_api


def test_authenticated_chunk_management_and_rank(contracts: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = contracts
    tenant = env["users"][0]
    kb, other, _ = env["datasets"]
    doc, other_doc, _ = env["documents"]
    monkeypatch.setenv("DOC_ENGINE", "serenedb")
    store = resources._create_doc_store("serenedb")
    monkeypatch.setitem(vars(settings), "docStoreConn", store)
    monkeypatch.setitem(vars(settings), "retriever", Dealer(store))
    monkeypatch.setattr(search, "db_connection", dataset_api_service.db_connection)
    monkeypatch.setattr(sys.modules["api.apps.restful_apis.chunk"], "db_connection", dataset_api_service.db_connection)
    table = "multirag_" + tenant
    identifier, neighbor, compiled = (uuid4().hex for _ in range(3))
    path = f"/datasets/{kb}/documents/{doc}/chunks"
    try:
        assert index_name(tenant, ["One", "Two"]) == [table] and index_name_one(tenant, "One") == table
        api(env, "PUT", f"/datasets/{kb}", {"pagerank": 3})
        assert stored(env, kb)["pagerank"] == 3
        assert (
            store.insert(
                [{"id": identifier, "doc_id": doc, "available_int": 0, "content_with_weight": "private dormant source"}, {"id": compiled, "doc_id": doc, "compile_kwd": "skill", "available_int": 0}],
                table,
                kb,
            )
            == []
        )
        assert store.insert([{"id": neighbor, "doc_id": other_doc, "available_int": 1}], table, other) == []
        assert store.get(identifier, table, [kb]) is None
        with psycopg.connect(os.environ["SERENEDB_TEST_DSN"], autocommit=True) as independent:
            api(env, "PUT", f"/datasets/{kb}", {"pagerank": 9})
            assert stored(env, kb)["pagerank"] == 9
            assert independent.execute(f"SELECT {PAGERANK_FLD} FROM {table} WHERE id=%s", (identifier,)).fetchone() == (9,)
            assert independent.execute(f"SELECT {PAGERANK_FLD} FROM {table} WHERE id=%s", (neighbor,)).fetchone() == (None,)
            api(env, "PUT", f"/datasets/{kb}", {"pagerank": 0})
            assert independent.execute(f"SELECT {PAGERANK_FLD} FROM {table} WHERE id=%s", (identifier,)).fetchone() == (None,)
            listing = api(env, "GET", path, params={"available": False})["data"]
            assert listing["total"] == 1 and [row["id"] for row in listing["chunks"]] == [identifier]
            assert api(env, "GET", path + "/" + identifier)["data"]["available_int"] == 0
            for credential, chunk in ((env["keys"][1], identifier), (env["keys"][0], neighbor), (env["keys"][0], compiled)):
                denied = request_api(env, "PATCH", path + "/" + chunk, credential=credential, payload={"available": True})
                assert denied.status_code == 200 and denied.json()["code"] != 0, denied.text
            assert independent.execute(f"SELECT available_int FROM {table} WHERE kb_id=%s", (kb,)).fetchall() == [(0,), (0,)]
            api(env, "PATCH", path + "/" + identifier, {"available": True})
            assert independent.execute(f"SELECT available_int FROM {table} WHERE id=%s", (identifier,)).fetchone() == (1,)
            assert store.get(identifier, table, [kb])["doc_id"] == doc
            # Status updates must include disabled source rows when SQL counts lag.
            parent = uuid4().hex
            assert store.insert([{"id": parent, "doc_id": doc, "available_int": 0, "content_with_weight": "上下文"}], table, kb) == []
            assert store.update({"id": identifier}, {"mom_id": parent}, table, kb)
            children = [
                {
                    "chunk_id": identifier,
                    "doc_id": doc,
                    "kb_id": kb,
                    "mom_id": parent,
                    "similarity": 0.65,
                    "term_similarity": 0.2,
                    "vector_similarity": 0.9,
                    "content_ltks": "child",
                    "vector": [1.0, 0.0],
                }
            ]
            for status in (0, 1):
                api(env, "POST", f"/datasets/{kb}/documents/batch-update-status", {"doc_ids": [doc], "status": status})
                assert dict(independent.execute(f"SELECT id,available_int FROM {table}").fetchall()) == {identifier: status, parent: 0, compiled: 0, neighbor: 1}
                contexts = settings.retriever.retrieval_by_children(children, [tenant])
                if not status:
                    assert contexts == []
                else:
                    assert len(contexts) == 1 and contexts[0]["text"] == "上下文" and contexts[0]["chunk_id"] == parent
                    assert contexts[0]["term_similarity"] == 0.2 and contexts[0]["vector_similarity"] == 0.9
                assert store.get(parent, table, [kb]) is None
            assert store.source_parent(table, kb, doc, identifier, compiled) is None
            assert store.source_parent(table, other, doc, identifier, parent) is None
            assert store.delete({"id": identifier}, table, kb) == 1
            assert store.source_parent(table, kb, doc, identifier, parent) is None
    finally:
        store._run(f"DROP TABLE IF EXISTS {table}", fetch=False)
        store.close()
