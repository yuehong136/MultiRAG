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


async def test_rank_and_citations_use_exact_tenant_dataset_bindings(management_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from types import SimpleNamespace

    import numpy as np
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from api.db import db_models
    from core.utils.serenedb_conn import SereneDBConnection

    monkeypatch.setenv("DOC_ENGINE", "serenedb")
    env = management_api
    owner, external, _ = env["users"]
    k1, k2, k3 = env["datasets"]
    d1, d2, d3 = env["documents"]
    local, foreign = "multirag_" + owner, "multirag_" + external
    db = create_async_engine(env["engine"].url, poolclass=NullPool)
    monkeypatch.setattr(db_models, "async_session_factory", async_sessionmaker(db, expire_on_commit=False))
    store = SereneDBConnection()
    dealer = Dealer(store)
    encodings = []

    def encode(text: str) -> tuple[list[float], int]:
        encodings.append(text)
        return [1.0, 0, 0, 0], 1

    embedding = SimpleNamespace(encode_queries=encode)

    def row(i: str, d: str, *, hidden: bool = False, compiled: bool = False) -> dict[str, Any]:
        return {
            "id": i,
            "doc_id": d,
            "docnm_kwd": "source.txt",
            "content_with_weight": "alpha " + i,
            "content_ltks": "alpha " + i,
            "q_4_vec": [2.0, 0, 0, 0],
            "available_int": int(not hidden),
            **({"compile_kwd": "wiki"} if compiled else {}),
        }

    async def retrieve(mode: dict[str, Any], *, tenants: str | list[str] = owner, selected: list[str] | None = None, **kwargs: Any) -> list[dict[str, Any]]:
        ids = [k1, k2] if selected is None else selected
        result = await dealer.retrieval("alpha", None, embedding, tenants, ["renamed"] * len(ids), 1, 20, kb_ids=ids, similarity_threshold=0, search_mode=mode, rank_feature={}, **kwargs)
        return result["chunks"]

    try:
        store.insert([row("first", d1), row("disabled", d1, hidden=True), row("wiki", d1, compiled=True), row("deleted", uuid4().hex)], local, k1)
        store.insert([row("second", d2)], local, k2)
        store.insert([row("third", d3)], foreign, k3)
        # These intentionally conflicting copies must never be joined by a
        # Cartesian product of authorized tenants and authorized dataset IDs.
        store.insert([row("misplaced", d3)], local, k3)
        store.insert([row("moved", d1)], foreign, k1)
        assert not await retrieve({"dense": {}}, selected=[])
        assert not await retrieve({"dense": {}}, doc_ids=[])
        assert not encodings
        # Both asynchronous inverted indexes must contain even the intentionally
        # misplaced records before a negative scope result proves anything.
        with psycopg.connect(os.environ["SERENEDB_TEST_DSN"], autocommit=True, prepare_threshold=None) as sql:
            for table, expected in [(local, {"first", "second", "disabled", "wiki", "deleted", "misplaced"}), (foreign, {"moved", "third"})]:
                assert {row[0] for row in sql.execute(f"SELECT id FROM {table}")} == expected
                deadline = asyncio.get_running_loop().time() + 10
                while (
                    ready := {row[0] for row in sql.execute(f"SELECT id,BM25(idx_{table}.tableoid) AS score FROM idx_{table} WHERE content_ltks @@ %s ORDER BY score DESC LIMIT 50", ("alpha",))}
                ) != expected:
                    assert asyncio.get_running_loop().time() < deadline, (ready, expected)
                    await asyncio.sleep(0.05)
        results = await retrieve({"sparse": {}})
        assert {r["chunk_id"] for r in results} == {"first", "second"}
        assert all(r["term_similarity"] is r["vector_similarity"] is None for r in results)
        assert not encodings
        results = await retrieve({"dense": {}}, tenants=[owner, owner])
        assert encodings == ["alpha"]
        assert {r["chunk_id"] for r in results} == {"first", "second"}
        assert all(r["vector"] == [2.0, 0, 0, 0] and r["vector_similarity"] == pytest.approx(1) for r in results)
        hybrid = {"hybrid": {"weight_sparse": 0.3, "weight_dense": 0.7}}
        results = await retrieve(hybrid, tenants=[owner, owner, external], selected=[k1, k2, k3])
        assert {r["chunk_id"] for r in results} == {"first", "second", "third"}
        assert all(r["similarity"] == pytest.approx(0.3 * r["term_similarity"] + 0.7 * r["vector_similarity"]) for r in results)
        assert len(encodings) == 2
        seen = []

        def rerank(question: str, texts: list[str]) -> tuple[np.ndarray, int]:
            seen.extend(texts)
            return np.full(len(texts), 0.4), 1

        results = await retrieve(hybrid, rerank_mdl=SimpleNamespace(similarity=rerank), vector_similarity_weight=0.8)
        assert sorted(seen) == ["alpha first", "alpha second"]
        assert all(r["similarity"] == pytest.approx(0.2 * r["term_similarity"] + 0.8 * 0.4) for r in results)
        assert await dealer.fetch_chunk_vectors(["first", "wiki", "disabled", "second"], [owner], [k1], 4, kb_names=["renamed"], doc_ids=[d1]) == {"first": [2.0, 0, 0, 0]}
        with pytest.raises(ValueError):
            await retrieve(hybrid, tenants=[owner, external], selected=[k1, k2, k3])
    finally:
        for name in (local, foreign):
            store._run("DROP TABLE IF EXISTS " + name, fetch=False)
        store.close()
        await db.dispose()
