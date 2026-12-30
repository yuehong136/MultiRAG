"""Use the actual dealer and SQL adapter with a private SereneDB."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

from core.nlp.search import Dealer, index_name, index_name_one
from core.utils.serenedb_conn import SearchResult, SereneDBConnection


def test_sql_retrieval_uses_one_authorized_table_per_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOC_ENGINE", "serenedb")
    tenant = uuid4().hex
    table = f"multirag_{tenant}"
    assert index_name(tenant, ["name", "改名"]) == [table]
    assert index_name([tenant, "other", tenant], ["name", "n", "renamed"]) == [table, "multirag_other"]
    assert index_name_one(tenant, "renamed") == table
    store = SereneDBConnection()
    try:
        store.insert(
            [
                {"id": "a", "doc_id": "doc", "docnm_kwd": "25% profit", "chunk_data": {"cost": 5}},
                {"id": "b", "doc_id": "excluded", "docnm_kwd": "25% profit", "chunk_data": {"cost": 20}},
                {"id": "c", "doc_id": "doc", "available_int": 0, "docnm_kwd": "25% profit", "chunk_data": {"cost": 999}},
            ],
            table,
            "kb",
        )
        store.insert([{"id": "d", "doc_id": "doc", "docnm_kwd": "25% profit", "chunk_data": {"cost": 999}}], table, "other")
        dealer = Dealer(store)
        query = f"SELECT SUM(CAST(json_extract_string(chunk_data, 'cost') AS INTEGER)) AS amount FROM {table} WHERE doc_id='doc' AND docnm_kwd='25% profit'"
        assert dealer.sql_retrieval(query, table_name=table, kb_ids=["kb"])["rows"] == [[5]]
        with pytest.raises(ValueError):
            dealer.sql_retrieval(query)
        with pytest.raises(ValueError):
            dealer.sql_retrieval(query, table_name=table, kb_ids=[])
        with pytest.raises(ValueError):
            dealer.sql_retrieval(query, table_name="multirag_someone_else", kb_ids=["kb"])
    finally:
        store._run(f"DROP TABLE IF EXISTS {table}", fetch=False)
        store.close()


def test_serenedb_retrieval_vectors_lexical_and_aggregation() -> None:
    import time

    from common.doc_store.doc_store_base import FusionExpr, MatchDenseExpr, MatchTextExpr, OrderByExpr

    table = "multirag_" + uuid4().hex
    other = "multirag_" + uuid4().hex
    engine = SereneDBConnection()
    try:

        def row(id: str, body: str, vector: list[float] | None, **extra: object) -> dict:
            result: dict = {"id": id, "doc_id": "doc", "docnm_kwd": "研究", "content_with_weight": body + " <span>测试</span>", "content_ltks": body, "tag_kwd": ["a", "b"], **extra}
            if vector is not None:
                result["q_4_vec"] = vector
            return result

        def query(exprs: list[Any], **options: Any) -> SearchResult:
            return engine.search(
                ["*"],
                [],
                options.get("condition", {}),
                exprs,
                OrderByExpr().asc("id"),
                options.get("offset", 0),
                options.get("limit", 10),
                options.get("tables", [table]),
                options.get("datasets", ["k"]),
                agg_fields=options.get("agg"),
                include_unavailable=options.get("include", False),
            )

        unit = [1.0, 0, 0, 0]
        rows = [
            row("a", "alpha alpha", unit),
            row("b", "beta", [0, 1, 0, 0]),
            row("c", "gamma", [-1, 0, 0, 0], pagerank_fea=99),
            row("d", "alpha", None),
            row("e", "alpha", unit, available_int=0),
            row("g", "alpha", unit, compile_kwd="wiki"),
            row("r", "alpha", unit, removed_kwd="Y"),
        ]
        engine.insert(rows, table, "k")
        engine.insert([row("f", "alpha", unit)], table, "wrong")
        engine.insert([row("z", "zeta", unit)], other, "adjacent")
        engine.insert([row("misplaced", "alpha", unit)], other, "k")
        with pytest.raises(ValueError):
            query([], tables=[table, other])
        scoped_tables = engine.search(["id"], [], {}, [], OrderByExpr(), 0, 10, [table, other], ["wrong", "adjacent"])
        assert engine.get_doc_ids(scoped_tables) == ["f", "z"]
        assert engine.get_doc_ids(query([], tables=[table, other], datasets=["wrong", "k"])) == ["f", "misplaced"]
        with pytest.raises(ValueError):
            engine.search(["id"], [], {}, [], OrderByExpr(), 0, 10, [table, other], ["wrong", "k", "extra"])
        with pytest.raises(ValueError, match="ownership"):
            engine.search(["id"], [], {}, [], OrderByExpr(), 0, 10, [table, other], ["k", "k"])
        scoped = query([], agg=["tag_kwd"], limit=2)
        assert scoped.total == 4 and engine.get_doc_ids(scoped) == ["a", "b"]
        assert engine.get_aggregation(scoped, "tag_kwd") == [("a", 4), ("b", 4)]
        assert engine.get_doc_ids(query([], tables=[table, other], datasets=["k", "adjacent"], offset=2)) == ["c", "d", "z"]
        assert not query([], condition={"available_int": 0}).chunks
        assert engine.get_doc_ids(query([], condition={"available_int": 0}, include=True)) == ["e"]
        assert engine.get_highlight(scoped, ["测试"], "content_with_weight")["a"] == "alpha alpha &lt;span&gt;<em>测试</em>&lt;/span&gt;"
        dense = MatchDenseExpr("q_4_vec", unit, "float", "cosine", 20, {"similarity": 0.0})
        text = MatchTextExpr(["content_ltks"], "alpha^2", 20)
        fusion = FusionExpr("weighted_sum", 20, {"weights": "0.3,0.7"})
        all_dense = MatchDenseExpr("q_4_vec", unit, "float", "cosine", 20)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if set(engine.get_doc_ids(query([text]))) == {"a", "d"} and set(engine.get_doc_ids(query([all_dense]))) == {"a", "b", "c"}:
                break
            time.sleep(0.1)
        assert set(engine.get_doc_ids(query([text]))) == {"a", "d"}
        assert engine.get_doc_ids(query([dense])) == ["a", "b"]
        dense.extra_options["similarity"] = 0.1
        hybrid = query([text, dense, fusion])
        assert engine.get_doc_ids(hybrid) == ["a", "d"]
        assert 0 < hybrid.chunks[1]["_score"] < hybrid.chunks[0]["_score"]
        assert engine.get_doc_ids(query([dense])) == ["a"]
        dense.extra_options.clear()
        assert set(engine.get_doc_ids(query([dense]))) == {"a", "b", "c"}
        with pytest.raises(ValueError):
            query([MatchDenseExpr("q_4_vec", [0, 1], "float", "cosine", 2)])
        assert engine.update({"id": "a"}, {"available_int": 0}, table, "k")
        assert "a" not in engine.get_doc_ids(query([text, dense, fusion]))
        assert engine.delete({"id": "d"}, table, "k") == 1
        assert not query([text]).chunks
    finally:
        for name in (table, other):
            engine._run(f"DROP TABLE IF EXISTS {name}", fetch=False)
        engine.close()
