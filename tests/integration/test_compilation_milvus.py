"""Real Milvus vectors and visibility. Only the model responses are controlled."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from common import settings
from common.doc_store.doc_store_base import MatchDenseExpr, MatchTextExpr, OrderByExpr
from common.doc_store.document_history import document_history
from core.advanced_rag.knowlege_compile import structure, wiki
from core.nlp import search
from core.utils.compilation_index import CompilationIndex
from core.utils.compilation_store import CompilationStore
from tests.support.raptor_storage import raptor_storage as raptor_storage


@pytest.fixture
def compiled(raptor_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> tuple[CompilationIndex, dict[str, Any]]:
    env = raptor_storage
    tenant, kb, doc, source = (uuid4().hex for _ in range(4))
    monkeypatch.setattr(search, "index_name_one", lambda *args: env["collection"])
    monkeypatch.setitem(vars(settings), "docStoreConn", env["store"])
    assert not env["store"].insert([{"id": source, "doc_id": doc, "kb_id": kb, "content_with_weight": "source", "q_2_vec": [1.0, 0.0], "extra": {}}], env["collection"], kb)
    return CompilationIndex(tenant, kb, "test"), {**env, "doc": doc, "source": source}


async def test_native_compilation_recall_scope_and_page_reconciliation(compiled: tuple[CompilationIndex, dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    index, env = compiled
    kb = index.kb_id
    row = {
        "id": "page",
        "compile_kwd": "wiki_page",
        "title_kwd": "Apple",
        "slug_kwd": "topic/apple",
        "page_type_kwd": "topic",
        "doc_id": env["doc"],
        "content_with_weight": "果树" * 44000,
        "q_2_vec": [1.0, 0.0],
    }
    manifests = index.write([row, {**row, "id": "pear", "slug_kwd": "topic/pear", "title_kwd": "Pear", "q_2_vec": [0.0, 1.0]}, {"id": "nav", "compile_kwd": "skill", "md_with_weight": "notes"}])
    assert all("content_with_weight" not in m and "q_2_vec" not in m for m in manifests)
    assert len(manifests[0]["parts"]) > 1
    assert index.read(manifests)[0] == {**row, "kb_id": kb}
    wrong = CompilationIndex("another", kb, "test")
    assert not wrong.rank(manifests, [1.0, 0.0], 1)
    assert not CompilationIndex(index.tenant_id, "foreign", "test").rank(manifests, [1.0, 0.0], 1)
    assert [m["id"] for m in index.rank(manifests, [0.1, 0.9], 2, 0.8)] == ["pear"]
    assert not index.rank(manifests, [-1.0, 0.0], 1, 0.2)
    with pytest.raises(ValueError):
        index.rank(manifests, [1.0, 0.0, 0.0], 1)
    unpublished = index.write([{**row, "q_2_vec": [-1.0, 0.0]}])
    assert unpublished[0]["parts"][0] != manifests[0]["parts"][0]
    assert not index.rank(manifests, [-1.0, 0.0], 1, 0.8)
    index.remove(unpublished)
    original = env["store"]
    args = (["id", "content_with_weight"], [], {"kb_id": [kb]})
    for expr in ([], [MatchDenseExpr("q_2_vec", [1.0, 0.0], "float", "cosine", 10)]):
        res = original.search(*args, expr, OrderByExpr(), 0, 10, env["collection"], [kb])
        assert [r.get("pk") or r.get("id") for r in res[0]] == [env["source"]]
    assert [r["id"] for r in document_history(original, env["collection"], kb, env["doc"])] == [env["source"]]
    assert original.document_chunk_count(env["doc"], env["collection"], kb) == 1
    assert original.get(manifests[0]["parts"][0], env["collection"], [kb]) is None
    with CompilationStore(index.tenant_id, kb, [], index.read(manifests), index=index).activate():
        model = SimpleNamespace(encode=lambda texts: ([[1.0, 0.0], [0.8, 0.6], [-1.0, 0.0]], 0))
        result = await wiki._wiki_reconcile_with_kb([{"name": s} for s in ["A", "B", "C"]], [], model, index.tenant_id, kb, 0.9, 0.7)
        assert [result[key]["action"] for key in ("A", "B", "C")] == ["UPDATE", "MAYBE", "CREATE"]
        assert result["B"]["similarity"] == pytest.approx(0.8)
    assert original.delete({"doc_id": env["doc"]}, env["collection"], kb) == 1
    assert index.read(manifests)[0]["content_with_weight"] == row["content_with_weight"]
    index.remove(manifests)
    assert not index.rank(manifests, [1.0, 0.0], 1)


async def test_structural_dedup_uses_native_similarity_and_template_scope(compiled: tuple[CompilationIndex, dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    index, env = compiled
    kb = index.kb_id
    model = SimpleNamespace(encode=lambda texts: ([[1.0, 0.0]], 1))
    judge = AsyncMock(return_value={"duplicated": True, "merged": {"name": "one", "description": "both"}})
    monkeypatch.setattr(structure, "gen_json", judge)
    doc = {
        "id": "first",
        "compile_kwd": "list",
        "content_with_weight": '{"name":"one","description":"hello"}',
        "compilation_template_ids": ["t1"],
        "source_chunk_ids": ["c1"],
        "knowledge_graph_kwd": "entity",
        "doc_id": env["doc"],
        "q_2_vec": [1.0, 0.0],
    }
    stage = CompilationStore(index.tenant_id, kb, [], [], index=index)
    with stage.activate():

        async def dedup(row: dict[str, Any]) -> str:
            stats = await structure.merge_compiled_structures([row], None, model, index.tenant_id, kb, 0.95)
            assert stats["graphs"] == 1 and stats["duplicates_dropped"] == 0
            assert stats["inserted"] + stats["updated"] == 1
            return "inserted" if stats["inserted"] else "updated"

        assert await dedup(doc) == "inserted"
        assert await dedup({**doc, "id": "other", "compilation_template_ids": ["t2"]}) == "inserted"
        assert await dedup({**doc, "id": "far", "q_2_vec": [0.0, 1.0]}) == "inserted"
        assert await dedup({**doc, "id": "near", "source_chunk_ids": ["c2"], "q_2_vec": [0.999, 0.001]}) == "updated"
        judge.assert_awaited_once()
        assert stage.rows["first"]["source_chunk_ids"] == ["c1", "c2"]
        assert stage.rows["first"]["name_kwd"] == "one"
        assert stage.rows["first"]["mention_count_int"] == 1
        assert {key for key, row in stage.rows.items() if row["knowledge_graph_kwd"] == "entity"} == {"first", "other", "far"}
        assert {row["compilation_template_ids"][0] for row in stage.rows.values() if row["knowledge_graph_kwd"] == "graph"} == {"t1", "t2"}
    assert env["reader"].query(env["collection"], filter=f'kb_id == "{kb}"', output_fields=["count(*)"], consistency_level="Strong")[0]["count(*)"] == 1


def test_partial_write_is_removed(compiled: tuple[CompilationIndex, dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    index, env = compiled
    insert = index.store.insert

    def fail_after_insert(*args: Any) -> list[str]:
        assert not insert(*args)
        return ["interrupted"]

    monkeypatch.setattr(index.store, "insert", fail_after_insert)
    with pytest.raises(RuntimeError, match="compilation write failed"):
        index.write([{"id": "draft", "compile_kwd": "wiki_page", "q_2_vec": [1.0, 0.0]}])
    rows = env["reader"].query(index.collection, filter=f'kb_id == "{index.kb_id}"', output_fields=["pk"], consistency_level="Strong")
    assert [r["pk"] for r in rows] == [env["source"]]


def test_current_mapping_mixed_vectors_and_bm25(compiled: tuple[CompilationIndex, dict[str, Any]]) -> None:
    index, env = compiled
    store, reader, kb = index.store, env["reader"], index.kb_id
    store.search_field_configs = store._load_search_field_configs()
    name = index.collection + "_mapped"
    assert not reader.has_collection(name)
    env["record"].update(mapped_collection=name, mapped_absent=False)
    env["save"]()
    try:
        assert store.create_idx(name, kb, 8)
        index.collection = name
        fields = {f["name"]: f for f in reader.describe_collection(name)["fields"]}
        assert all(fields[k].get("nullable") for k in ("compile_kwd", "compile_payload", "compile_tenant", "q_8_vec", "vector"))
        row = {"id": env["source"], "doc_id": env["doc"], "kb_id": kb, "content_with_weight": "kiwi orchard", "q_8_vec": [1.0] * 8}
        from core.nlp import tokenize
        from core.svr.task_executor import convert_data_types

        tokenize(row, "kiwi orchard fietsen", False, language="Dutch")
        assert "fiets" in row["content_ltks"].split()
        source = convert_data_types({**row, "pk": row["id"]}, reader.describe_collection(name))
        assert not store.insert([source], name, kb)
        assert store.document_chunk_count(env["doc"], name, kb) == 1
        manifest = index.write([{**row, "id": "page", "compile_kwd": "wiki_page"}, {"id": "navigation", "compile_kwd": "skill"}])
        assert index.rank(manifest, [1.0] * 8, 1)[0]["id"] == "page"
        nav = reader.query(name, filter='compile_kwd == "skill"', output_fields=["q_8_vec"], consistency_level="Strong")
        assert len(nav) == 1 and nav[0]["q_8_vec"] is None
        keyword = MatchTextExpr(["content_ltks"], "fiets", 10, raw_text="fiets")
        matches = store.search(["id", "content_ltks"], [], {"kb_id": [kb]}, [keyword], OrderByExpr(), 0, 10, name, [kb])
        assert [hit.get("pk") or hit.get("id") for hit in matches[0]] == [env["source"]]
        expr = MatchTextExpr(["content_with_weight"], "kiwi", 10, raw_text="kiwi")
        hits = store.search(["id", "content_with_weight"], [], {"kb_id": [kb]}, [expr], OrderByExpr(), 0, 10, name, [kb])
        assert [r.get("pk") or r.get("id") for r in hits[0]] == [env["source"]]
    finally:
        if reader.has_collection(name):
            reader.drop_collection(name)
        env["record"]["mapped_absent"] = not reader.has_collection(name)
        env["save"]()
        assert env["record"]["mapped_absent"]


@pytest.mark.parametrize("failure", ["cancel", "search", "staging"])
async def test_interrupted_merge_drains_native_work_and_removes_private_keys(compiled: tuple[CompilationIndex, dict[str, Any]], monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    import asyncio
    from threading import Event

    index, env = compiled
    kb = index.kb_id
    doc = {
        "id": "first",
        "compile_kwd": "list",
        "content_with_weight": '{"name":"one"}',
        "compilation_template_ids": ["t"],
        "source_chunk_ids": ["c1"],
        "knowledge_graph_kwd": "entity",
        "doc_id": env["doc"],
        "q_2_vec": [1.0, 0.0],
    }
    stage = CompilationStore(index.tenant_id, kb, [], [doc], index=index)
    ready, release, finished = Event(), Event(), Event()
    rank = index.rank

    def wait(*args: Any) -> Any:
        try:
            ready.set()
            assert release.wait(15)
            if failure == "search":
                raise RuntimeError("controlled search failure")
            return rank(*args)
        finally:
            finished.set()

    monkeypatch.setattr(index, "rank", wait)
    if failure == "staging":
        monkeypatch.setattr(stage, "insert", lambda *_: ["rejected"])
        monkeypatch.setattr(structure, "gen_json", AsyncMock(return_value={"duplicated": False}))
    with stage.activate():
        job = asyncio.create_task(structure.merge_compiled_structures([{**doc, "id": "next"}], None, None, index.tenant_id, kb))
        try:
            assert await asyncio.to_thread(ready.wait, 8)
            if failure == "cancel":
                job.cancel()
                await asyncio.sleep(0)
                assert not job.done()
            release.set()
            with pytest.raises(asyncio.CancelledError if failure == "cancel" else RuntimeError):
                await job
            assert finished.is_set() and list(stage.rows) == ["first"]
        finally:
            release.set()
            await asyncio.gather(job, return_exceptions=True)
    rows = env["reader"].query(index.collection, filter=f'kb_id == "{kb}"', output_fields=["pk"], consistency_level="Strong")
    assert [r["pk"] for r in rows] == [env["source"]]


def test_search_stages_vector_heads_and_reclaims_expired_snapshots(compiled: tuple[CompilationIndex, dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    index, env = compiled
    kb = index.kb_id
    row = {
        "id": "large",
        "compile_kwd": "wiki_page",
        "doc_id": env["doc"],
        "content_with_weight": "page" * 44000,
        "q_2_vec": [1.0, 0.0],
    }
    stage = CompilationStore(index.tenant_id, kb, [], [row, {**row, "id": "other", "doc_id": "other"}], index=index)
    query = MatchDenseExpr("q_2_vec", [1.0, 0.0], "float", "cosine", 1)

    def read() -> list[dict[str, Any]]:
        return stage.search([], [], {"doc_id": [env["doc"]]}, [query], OrderByExpr(), 0, 1, kb, [kb])

    def heads() -> list[dict[str, Any]]:
        return list(env["reader"].query(env["collection"], filter=f'kb_id == "{kb}" && compile_kwd is not null', output_fields=["pk", "compile_payload"], consistency_level="Strong"))

    cleanup = index.remove
    removed: list[list[str]] = []

    def lose_first_ack(rows: list[dict[str, Any]]) -> None:
        cleanup(rows)
        removed.append([part for item in rows for part in item["parts"]])
        if len(removed) == 1:
            raise TimeoutError("Lost acknowledgment")

    monkeypatch.setattr(index, "remove", lose_first_ack)
    with stage.activate():
        assert read()[0]["content_with_weight"] == row["content_with_weight"]
        (initial,) = heads()
        assert "content_with_weight" not in initial["compile_payload"] and len(initial["compile_payload"]) < 500
        assert read()[0]["id"] == row["id"] and heads() == [initial]
        stage.insert([{**row, "content_with_weight": "changed"}], kb, kb)
        assert read()[0]["content_with_weight"] == "changed"
        (new,) = heads()
        assert new["pk"] != initial["pk"] and removed == [[initial["pk"]]] * 2
        assert stage.delete({"id": row["id"]}, kb, kb) == 1
        assert read() == [] and heads() == []
        assert removed[-1] == [new["pk"]]
    assert not heads()


def test_entity_and_relation_search_keys_survive_physical_roundtrip(compiled: tuple[CompilationIndex, dict[str, Any]]) -> None:
    index, env = compiled
    doc = env["doc"]
    rows = [
        structure._structure_row({"name": "A", "mention_count": 4}, "list", doc, ["one"], [1.0, 0.0], "entity", compilation_template_id="first"),
        structure._structure_row({"source": "A", "target": "B"}, "list", doc, ["two"], [0.0, 1.0], "relation", compilation_template_id="second"),
    ]
    manifests = index.write(rows)
    try:
        entity, relation = manifests
        assert entity["scope_kwd"] == relation["scope_kwd"] == "doc"
        records = env["reader"].query(env["collection"], filter='scope_kwd == "doc"', output_fields=["pk", "scope_kwd"], consistency_level="Strong")
        assert {r["pk"] for r in records} == set(entity["parts"] + relation["parts"])
        assert (entity["name_kwd"], entity["mention_count_int"], entity["compilation_template_ids"]) == ("a", 4, ["first"])
        assert (relation["from_entity_kwd"], relation["to_entity_kwd"], relation["compilation_template_ids"]) == ("A", "B", ["second"])
        for actual, source in zip(index.read(manifests), rows, strict=True):
            assert source.items() <= actual.items()
    finally:
        index.remove_verified(manifests)


def test_renamed_wiki_reads_previous_immutable_parts_without_reclassifying_session_graph(compiled: tuple[CompilationIndex, dict[str, Any]]) -> None:
    index, env = compiled
    body = {"id": "legacy", "compile_kwd": "artifact_page", "content_with_weight": "文" * 20000, "q_2_vec": [1.0, 0.0], "source_doc_ids": [env["doc"]]}
    page, draft = index.write([body, {"id": "draft", "compile_kwd": "artifact_page_draft", "artifact_slug_kwd": "topic/test"}])
    try:
        assert len(page["parts"]) > 1
        renamed = {**page, "compile_kwd": "wiki_page", "source_doc_ids": ["retained"]}
        assert index.rank([renamed], [1.0, 0.0], 1)[0]["id"] == "legacy"
        assert index.read([renamed]) == [{**body, "kb_id": index.kb_id, "compile_kwd": "wiki_page", "source_doc_ids": ["retained"]}]
        assert index.read([page]) == [{**body, "kb_id": index.kb_id}]
        assert index.read([{**draft, "compile_kwd": "wiki_page_draft"}])[0]["wiki_slug_kwd"] == "topic/test"
        with pytest.raises(ValueError, match="Mismatched compilation kind"):
            index.read([{**page, "compile_kwd": "wiki_page_draft"}])
    finally:
        index.remove([page, draft])
