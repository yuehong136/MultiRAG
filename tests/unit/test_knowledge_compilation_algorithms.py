import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import numpy as np
import pytest

from common.exceptions import TaskCanceledException
from core.advanced_rag.knowlege_compile import dataset_nav, structure, wiki
from core.advanced_rag.knowlege_compile.raptor import RecursiveAbstractiveProcessing4TreeOrganizedRetrieval as Raptor
from core.utils.compilation_store import CompilationStore


@pytest.mark.parametrize("builder", ["raptor", "psi"])
async def test_summary_tracks_leaf_evidence(monkeypatch: pytest.MonkeyPatch, builder: str) -> None:
    raptor = Raptor(2, SimpleNamespace(max_length=4096), None, "{cluster_content}", tree_builder=builder)

    async def summarize(*args: Any) -> tuple[str, np.ndarray]:
        return "合并主题\n摘要", np.array([1.0, 1.0])

    monkeypatch.setattr(raptor, "_summarize_texts", summarize)
    originals = [("A", [0, 1], ["a", "b"]), ("B", [1, 0], ["b", "c"])]
    tree = await raptor(originals, 42, is_tree=True)
    assert tree["title"] == "合并主题"
    assert sorted(tree["source_chunk_ids"]) == ["a", "b", "c"]
    assert len(originals) == 2
    flat, layers = await raptor(originals, 42)
    assert sorted(flat[-1][2]) == ["a", "b", "c"]
    assert layers == [(0, 2), (2, 3)]
    assert await raptor(originals[:1], 42, is_tree=True) is None


def test_wiki_rejects_unknown_chunk_references_and_scaffolding() -> None:
    extract = {"entities": [{"name": "Apple", "source_chunk_id": "C1"}, {"name": "Pear", "source_chunk_id": "C9"}, {"name": "C2", "source_chunk_id": "C2"}]}
    merged, rows = wiki._wiki_resolve_chunk_ids(extract, {"C1": "real-1", "C2": "real-2"})
    assert merged["entities"] == [{"name": "Apple", "chunk_ids": ["real-1"]}]
    assert rows["real-1"]["entities"] == merged["entities"]
    assert rows["real-2"]["entities"] == []


async def test_nav_round_trip_preserves_document_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from core.utils.compilation_store import CompilationStore

    class Embedding:
        def encode(self, texts: list[str]) -> tuple[list[list[float]], int]:
            vectors = {"unrelated": [0.0, 1.0], "branch": [0.6, 0.8]}
            return [vectors.get(text, [1.0, 0.0]) for text in texts], 0

    store = CompilationStore("tenant", "kb", [], [])
    model = Embedding()
    chat = SimpleNamespace(async_chat=AsyncMock(return_value="topic"))

    async def put(doc: str, text: str) -> None:
        await dataset_nav.upsert_dataset_nav_doc("tenant", "kb", doc, text, model, chat)

    with store.activate():
        await put("a", "甲")
        await put("a", "甲")
        chat.async_chat.assert_not_awaited()
        await put("branch", "branch")
        branch = store.rows[dataset_nav._nav_doc_id("branch")]
        assert branch["depth_int"] == 2
        await put("branch", "unrelated")
        assert store.rows[branch["id"]]["depth_int"] == 1
        await dataset_nav.remove_dataset_nav_doc("tenant", "kb", "branch", model, chat)
        assert len(store.rows) == 2
        monkeypatch.setattr(dataset_nav, "_MAX_DOCS_PER_CLUSTER", 2)
        for key in ("b", "c", "d"):
            await put(key, key)
        docs = [r for r in store.rows.values() if r["type_kwd"] == "nav_doc"]
        assert sorted(r["doc_id"] for r in docs) == list("abcd")
        for row in docs:
            parent = store.rows[dataset_nav._nav_cluster_id("kb", row["parent_kwd"])]
            assert row["depth_int"] == parent["depth_int"] + 1 and row["doc_id"] in parent["doc_ids_kwd"]
        assert len({r["parent_kwd"] for r in docs}) >= 2
        with pytest.raises(ValueError, match="scope"):
            await dataset_nav.upsert_dataset_nav_doc("foreign", "kb", "a", "new", model, chat)
        for key in "abcd":
            await dataset_nav.remove_dataset_nav_doc("tenant", "kb", key, model, chat)
        assert not store.rows


async def test_skill_folders_are_unique_and_link_source_documents(monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    from unittest.mock import AsyncMock

    from common.exceptions import TaskCanceledException
    from core.svr.dataset_skill_generator import generate_skills

    chat = SimpleNamespace(max_length=4096, async_chat=AsyncMock(return_value="same-label"))
    docs = [{"id": str(i), "chunks": [{"content_with_weight": f"Doc {i}"}]} for i in range(10)]
    monkeypatch.setattr(Raptor, "_summarize_texts", AsyncMock(return_value=("topic", np.array([1.0, 2.0]))))
    monkeypatch.setattr(Raptor, "clustering", lambda self, vecs, seed: (2, [i % 2 for i in range(len(vecs))]))
    rows = await generate_skills("kb", docs, chat, None, lambda: False)
    assert len({r["id"] for r in rows}) == len(rows) == 13
    tree = json.loads(rows[-1]["skill_with_weight"])
    assert [len(n["children_kwd"]) for n in tree] == [5, 5]
    assert {r["skill_kwd"] for r in rows[:-1] if not r["children_kwd"]} == {c["skill_kwd"] for n in tree for c in n["children_kwd"]}
    assert {doc for r in rows[:-1] for doc in r["source_doc_ids"]} == {d["id"] for d in docs}
    with pytest.raises(TaskCanceledException):
        await generate_skills("kb", docs, chat, None, lambda: True)
    with pytest.raises(ValueError, match="No source text"):
        await generate_skills("kb", [], chat, None, lambda: False)


async def test_model_pool_prioritizes_publication_and_releases_canceled_tickets() -> None:
    pool = structure.LLMCallPool(1)
    order: list[str] = []
    gate = asyncio.Event()

    async def respond(system: str, history: list[dict[str, Any]], **kwargs: Any) -> str:
        order.append(system)
        if system == "hold":
            await gate.wait()
        if system == "broken":
            raise RuntimeError("failed call")
        return system

    chat = SimpleNamespace(async_chat=respond, max_length=8192)
    extract, merge = pool.wrap(chat, priority=30), pool.wrap(chat, priority=20)
    assert extract.max_length == merge.max_length == 8192
    calls = [asyncio.create_task(model.async_chat(label, [])) for model, label in [(extract, "hold"), (extract, "a"), (merge, "cancel"), (merge, "broken"), (merge, "b"), (extract, "c")]]
    try:
        await asyncio.sleep(0)
        assert order == ["hold"]
        calls[2].cancel()
        with pytest.raises(asyncio.CancelledError):
            await calls[2]
        gate.set()
        async with asyncio.timeout(3):
            results = await asyncio.gather(*calls, return_exceptions=True)
        assert isinstance(results[3], RuntimeError)
        assert order == ["hold", "broken", "b", "a", "c"]
        assert await merge.async_chat("next", []) == "next"
    finally:
        gate.set()
        await asyncio.gather(*calls, return_exceptions=True)


def _row(name: str, *, relation: str | None = None, vector: list[float] | None = None, template: str = "temp") -> dict[str, Any]:
    item = {"name": name} if relation is None else {"source": name, "target": relation}
    return structure._structure_row(item, "hypergraph", "doc", [name + (relation or "")], vector or [1.0, 0.0], "relation" if relation else "entity", "source", "target", template, "knowledge_graph")


class _Vectors:
    def __init__(self) -> None:
        self.texts: list[str] = []

    def encode(self, texts: list[str]) -> tuple[list[list[float]], int]:
        self.texts.extend(texts)
        return [[1.0, 0.0] for _ in texts], len(texts)


async def test_local_alias_chain_rewrites_relation_keys_and_preserves_citations(monkeypatch: pytest.MonkeyPatch) -> None:
    embedding = _Vectors()
    judge = AsyncMock(
        side_effect=[
            {"duplicated": True, "merged": {"name": "AB"}},
            {"duplicated": True, "merged": {"name": "ABC"}},
            {"duplicated": True, "merged": {"source": "other", "target": "wrong", "description": "joined"}},
        ]
    )
    monkeypatch.setattr(structure, "gen_json", judge)
    rows = [_row("A"), _row("B"), _row("C"), _row("A", relation="Z"), _row("C", relation="Z")]
    compiled, aliases = await structure.prepare_structure_merge(rows, None, embedding)
    entity, edge = compiled
    assert structure._resolve_alias("B", aliases) == "ABC" and structure._resolve_alias("A", aliases) == "ABC"
    assert structure._resolve_alias("A", {"A": "B", "B": "A"}) == "A"
    assert entity["source_chunk_ids"] == ["A", "B", "C"] and edge["source_chunk_ids"] == ["AZ", "CZ"]
    assert entity["id"] == rows[0]["id"] and edge["id"] == rows[3]["id"]
    assert edge["from_entity_kwd"] == "ABC" and edge["to_entity_kwd"] == "Z"
    assert json.loads(edge["content_with_weight"]) == {"source": "ABC", "target": "Z", "description": "joined"}
    assert embedding.texts == ["AB", "ABC", "ABC Z", "ABC Z", "ABC Z joined"]
    for row in compiled:
        assert row["compilation_template_ids"] == ["temp"] and row["compilation_template_kind_kwd"] == "knowledge_graph"
        assert row["q_2_vec"] == [1.0, 0.0]


async def test_independent_components_run_together_and_never_blend_templates(monkeypatch: pytest.MonkeyPatch) -> None:
    active = 0
    simultaneous = asyncio.Event()

    async def decide(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal active
        active += 1
        if active == 2:
            simultaneous.set()
        await simultaneous.wait()
        return {"duplicated": False}

    monkeypatch.setattr(structure, "gen_json", decide)
    rows = [_row("A"), _row("B"), _row("C", vector=[0.0, 1.0]), _row("D", vector=[0.0, 1.0]), _row("E", template="other")]
    async with asyncio.timeout(3):
        result, aliases = await structure.prepare_structure_merge(rows, None, _Vectors())
    assert active == 2 and result == rows and not aliases


async def test_index_groups_update_existing_edges_and_keep_rejected_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    prior = [_row("A"), _row("A", relation="C"), _row("A", template="other")]
    store = CompilationStore("t", "kb", [], prior)
    embedding = _Vectors()
    judge = AsyncMock(return_value={"groups": [{"group_id": "0", "duplicate_indices": [0], "merged": {"name": "Canonical"}}]})
    monkeypatch.setattr(structure, "gen_json", judge)
    first, second = _row("B", vector=[1.0, 0.14]), _row("C", vector=[1.0, -0.14])
    aliases: dict[str, str] = {}
    with store.activate():
        stats = await structure.merge_compiled_structures([first, second], None, embedding, "t", "kb", prior_aliases=aliases)
        assert stats == {"inserted": 1, "updated": 1, "duplicates_dropped": 0, "graphs": 1}
        assert judge.await_count == 1 and aliases == {"A": "Canonical", "B": "Canonical"}
        assert store.rows[prior[0]["id"]]["source_chunk_ids"] == ["A", "B"]
        assert store.rows[prior[1]["id"]]["from_entity_kwd"] == "Canonical" and store.rows[prior[1]["id"]]["to_entity_kwd"] == "C"
        assert store.rows[prior[2]["id"]] == prior[2]
        assert second["id"] in store.rows and first["id"] not in store.rows
        assert embedding.texts == ["Canonical", "Canonical C"]
        # A subsequent relation-only flush must still use earlier decisions.
        await structure.merge_compiled_structures([_row("B", relation="D")], None, embedding, "t", "kb", prior_aliases=aliases)
        graph = next(row for row in store.rows.values() if row["knowledge_graph_kwd"] == "graph")
        assert [(edge["from"], edge["to"]) for edge in json.loads(graph["content_with_weight"])["relations"]] == [("Canonical", "C"), ("Canonical", "D")]
        assert embedding.texts[-1] == "Canonical D"


@pytest.mark.parametrize("response", [RuntimeError("unavailable"), {"duplicated": "false", "merged": {"name": "wrong"}}, {"duplicated": True, "merged": {}}, None])
async def test_bad_judgment_preserves_distinct_items(monkeypatch: pytest.MonkeyPatch, response: Any) -> None:
    judge = AsyncMock(side_effect=response) if isinstance(response, Exception) else AsyncMock(return_value=response)
    monkeypatch.setattr(structure, "gen_json", judge)
    first, second = _row("A"), _row("B")
    rows, aliases = await structure.prepare_structure_merge([first, second, {**first, "source_chunk_ids": ["again"]}], None, _Vectors())
    assert len(rows) == 2 and not aliases and rows[0]["source_chunk_ids"] == ["A", "again"]
    assert rows[1] == second and judge.await_count == 1


async def test_cancel_during_model_decision_is_never_downgraded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(structure, "gen_json", AsyncMock(side_effect=TaskCanceledException("cancel")))
    with pytest.raises(TaskCanceledException):
        await structure.prepare_structure_merge([_row("A"), _row("B")], None, _Vectors())
    with pytest.raises(TaskCanceledException):
        await structure.validate_and_correct_chain([_row("A", relation="B"), _row("A", relation="C")], {}, None, "timeline")


@pytest.mark.parametrize("indices", [[True], [-1], [0, 2], ["1"], [0, 0], None])
async def test_invalid_duplicate_indices_keep_every_incoming_row(monkeypatch: pytest.MonkeyPatch, indices: Any) -> None:
    judge = AsyncMock(return_value={"groups": [{"group_id": "0", "duplicate_indices": indices, "merged": {"name": "Unexpected"}}]})
    monkeypatch.setattr(structure, "gen_json", judge)
    old, first, second = _row("A"), _row("B", vector=[1.0, 0.14]), _row("C", vector=[1.0, -0.14])
    stage = CompilationStore("t", "kb", [], [old])
    with stage.activate():
        stats = await structure.merge_compiled_structures([first, second], None, _Vectors(), "t", "kb")
    assert stats == {"inserted": 2, "updated": 0, "duplicates_dropped": 0, "graphs": 1}
    assert judge.await_count == 1 and stage.rows[old["id"]] == old
    assert first["id"] in stage.rows and second["id"] in stage.rows


def test_reversed_canonical_decision_keeps_aliases_acyclic() -> None:
    aliases = structure._combine_aliases({"earliest": "middle", "middle": "recent", "other": "recent"}, {"recent": "earliest"})
    assert "earliest" not in aliases
    assert {structure._resolve_alias(name, aliases) for name in aliases} == {"earliest"}


async def test_index_groups_advance_one_survivor_across_model_rounds(monkeypatch: pytest.MonkeyPatch) -> None:
    sizes: list[int] = []
    old = _row("base")
    incoming = [_row(f"incoming {i}") for i in range(35)]
    stage = CompilationStore("t", "kb", [], [old])
    embedding = _Vectors()

    async def decide(system: str, prompt: str, *_: Any, **kwargs: Any) -> dict[str, Any]:
        (group,) = json.loads(prompt)
        assert group["existing"]["name"] == (f"round {len(sizes)}" if sizes else "base")
        sizes.append(len(group["incoming"]))
        return {"groups": [{"group_id": "0", "duplicate_indices": list(range(sizes[-1])), "merged": {"name": f"round {len(sizes)}"}}]}

    monkeypatch.setattr(structure, "gen_json", decide)
    with stage.activate():
        stats = await structure.merge_compiled_structures(incoming, None, embedding, "t", "kb", local_aliases={})
    assert sizes == [16, 16, 3] and embedding.texts == ["round 3"]
    assert stats == {"inserted": 0, "updated": 1, "duplicates_dropped": 34, "graphs": 1}
    assert stage.rows[old["id"]]["source_chunk_ids"] == ["base", *(f"incoming {i}" for i in range(35))]


async def test_oversized_decision_does_not_truncate_or_remove_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = SimpleNamespace(max_length=8)
    judge = AsyncMock(return_value={"duplicated": True, "merged": {"name": "not called"}})
    monkeypatch.setattr(structure, "gen_json", judge)
    groups = [(_row("a"), [_row("b"), _row("c")]), (_row("d"), [_row("e")])]
    assert await structure._judge_group_batch(groups, chat) == [([], None), ([], None)]
    judge.assert_not_awaited()


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("pageindex", "pageindex"),
        ("page_index", "page_index"),
        (" Page-Index ", "page_index"),
        (" KNOWLEDGE-GRAPH ", "hypergraph"),
        ("graph", "hypergraph"),
        ("timeline", "timeline"),
        (" list ", "list"),
    ],
)
def test_template_kind_is_not_an_alias_for_timeline(raw: str, normalized: str) -> None:
    assert structure._struct_infer_type({"kind": raw}) == normalized
    assert structure._struct_infer_type({"kind": raw, "compile_type": " SET "}) == "set"
    assert structure._struct_normalize_kind(None) == ""


async def test_timeline_cleanup_scopes_and_rebuilds_even_empty_graphs() -> None:
    def timeline(name: str, relation: str | None = None, **extra: Any) -> dict[str, Any]:
        return {**_row(name, relation=relation), "compile_kwd": "timeline", **extra}

    older = timeline("B", "C")
    del older["from_entity_kwd"], older["to_entity_kwd"]
    first = timeline("Straße")
    last = timeline("C")
    orphan = timeline("X")
    retained = [first, timeline("B"), last, timeline(" STRASSE ", " B "), older]
    unrelated = [
        timeline("same-kind", compilation_template_ids=["other"]),
        timeline("different-doc", doc_id="foreign"),
        timeline("different-kind", compile_kwd="knowledge_graph"),
        timeline("sequential", compile_kwd="list"),
        timeline("untagged", compilation_template_ids=[]),
    ]
    store = CompilationStore("tenant", "kb", [], [])
    store.insert([*retained, orphan, *unrelated], "kb", "kb")
    with store.activate():
        before = dict(store.rows)
        for tenant, kb in [("other", "kb"), ("tenant", "other")]:
            with pytest.raises(PermissionError):
                await structure.cleanup_timeline_isolated_entities(tenant, kb, "doc", "temp")
        assert store.rows == before
        assert await structure.cleanup_timeline_isolated_entities("tenant", "kb", "doc", "temp") == 1
        assert await structure.cleanup_timeline_isolated_entities("tenant", "kb", "doc", "temp") == 0
        graph_id = structure._struct_graph_row_id("doc", "timeline", "temp")
        assert set(store.rows) == {graph_id, *(row["id"] for row in [*retained, *unrelated])}
        graph = json.loads(store.rows[graph_id]["content_with_weight"])
        assert {item["name"] for item in graph["entities"]} == {"Straße", "B", "C"}
        assert len(graph["relations"]) == 2
        for key in ("other", None):
            assert await structure.cleanup_timeline_isolated_entities("tenant", "kb", "doc", key) == 1
            empty = store.rows[structure._struct_graph_row_id("doc", "timeline", key)]
            assert json.loads(empty["content_with_weight"]) == {"entities": [], "relations": []}
        assert all(store.rows[row["id"]] == before[row["id"]] for row in retained)


async def test_timeline_cleanup_uses_edges_beyond_the_first_page_and_rejects_partial_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    store = CompilationStore("tenant", "kb", [], [])
    rows = [{**_row(str(i)), "compile_kwd": "timeline"} for i in range(1001)]
    edge = {**_row("0", relation="1000"), "compile_kwd": "timeline"}
    store.insert([*rows, edge], "kb", "kb")
    with store.activate():
        with monkeypatch.context() as patch:
            patch.setattr(store, "delete", lambda *_: 0)
            with pytest.raises(RuntimeError, match="Incomplete timeline"):
                await structure.cleanup_timeline_isolated_entities("tenant", "kb", "doc", "temp")
        assert await structure.cleanup_timeline_isolated_entities("tenant", "kb", "doc", "temp") == 999
        assert set(store.rows) == {rows[0]["id"], rows[-1]["id"], edge["id"], structure._struct_graph_row_id("doc", "timeline", "temp")}


async def test_navigation_without_a_vector_and_stable_page_order() -> None:
    store = CompilationStore("t", "kb", [], [])
    with store.activate():
        for key, value in (("a", []), ("b", np.array([])), ("c", [0.0, 0.0])):
            embed = SimpleNamespace(encode=lambda *_args, v=value: ([v], 0))
            await dataset_nav.upsert_dataset_nav_doc("t", "kb", key, "Grounded title", embed, object())
        assert all(not any(name.startswith("q_") for name in row) for row in store.rows.values())
        assert len(store.rows) == 6
    assert not structure._struct_graph_relation({"source": "-1", "target": "A"})
    assert not structure._struct_graph_entity({"name": " -1 "})
    index = {
        "entities": [
            {"name": "old"},
            {"name": "second", "source_chunk_ids": ["y"]},
            {"name": "first", "source_chunk_ids": ["y", "x"]},
            {"name": "other", "source_chunk_ids": ["z"]},
            {"name": "first-part", "source_chunk_ids": ["x"]},
        ]
    }
    structure.order_page_index(index, ["x", "y", "x"])
    assert [row["name"] for row in index["entities"]] == ["first", "first-part", "second", "old", "other"]
    assert dataset_nav.page_index_summary(index) == "first\nfirst-part\nsecond\nold\nother"
    assert structure._struct_infer_type({"compile_type": "graph", "kind": "timeline"}) == "hypergraph"
    assert structure._struct_infer_type({"kind": "timeline"}) == "timeline"


async def test_navigation_search_uses_the_current_embedding_dimension(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from common.doc_store.doc_store_base import MatchDenseExpr, OrderByExpr

    for dim in (2, 5):
        store = CompilationStore("tenant", "kb", [], [])
        search = Mock(wraps=store.search)
        monkeypatch.setattr(store, "search", search)
        with store.activate():
            assert await dataset_nav._find_best_cluster("tenant", "kb", [], 0) == (None, None, 0.0)
            search.assert_not_called()
            vector = [float(i + 1) for i in range(dim)]
            model = SimpleNamespace(encode=lambda *_args, v=vector: ([v], 0))
            await dataset_nav.upsert_dataset_nav_doc("tenant", "kb", "doc", "Source", model, object())
            args = search.call_args.args
            (match,) = args[3]
            assert isinstance(match, MatchDenseExpr)
            assert (match.vector_column_name, match.embedding_data, match.embedding_data_type, match.distance_type, match.topn) == (f"q_{dim}_vec", vector, "float", "cosine", 1)
            assert isinstance(args[4], OrderByExpr) and args[5:] == (0, 1, "kb", ["kb"])
            assert args[2]["type_kwd"] == "nav_cluster"
            original = dict(store.rows)
            with pytest.raises(ValueError, match="Invalid navigation embedding"):
                await dataset_nav.upsert_dataset_nav_doc("tenant", "kb", "other", "Bad", SimpleNamespace(encode=lambda *_: ([[float("nan")]], 0)), object())
            assert store.rows == original


async def test_navigation_ranks_only_immediate_children_and_rejects_parent_cycles() -> None:
    vector = [1.0, 0.0]
    root = dataset_nav._make_nav_cluster_row("kb", "branch", "chosen", "root", 0, ["doc"], [0.8, 0.6])
    child = dataset_nav._make_nav_cluster_row("kb", "second", "chosen child", "branch", 1, ["doc"], [0.9, 0.1])
    leaf = dataset_nav._make_nav_doc_row("kb", "doc", "text", "second", 2, vector)
    sibling = dataset_nav._make_nav_cluster_row("kb", "sibling", "other", "root", 0, [], [0.0, 1.0])
    # A global top-1 would incorrectly pick this perfect match below a different parent.
    other = dataset_nav._make_nav_cluster_row("kb", "hidden", "other child", "sibling", 1, [], vector)
    store = CompilationStore("tenant", "kb", [], [other, sibling, leaf, child, root])
    with store.activate():
        assert (await dataset_nav._find_best_cluster("tenant", "kb", vector, 2))[:2] == ("second", "branch")
        root["parent_kwd"] = "second"
        original = dict(store.rows)
        with pytest.raises(ValueError, match="Cycle"):
            await dataset_nav.remove_dataset_nav_doc("tenant", "kb", "doc", object(), object())
        assert store.rows == original


async def test_page_index_marks_each_source_and_filters_references_before_embedding(monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.services.compilation_template_group_service import builtin_templates

    config = next(t["config"] for t in builtin_templates() if t["id"] == "page_index")
    assert [f["type"] for f in config["entity"]["fields"]] == ["title", "fact", "conclusion"]
    nodes = [
        {"name": "Visits", "type": "title", "source_chunk_ids": "c1"},
        {"name": "130 people", "type": "fact", "source_chunk_ids": [" c1 ", "foreign", "c1"]},
        {"name": "Growth", "type": "conclusion", "source_chunk_ids": ["c3"]},
    ]
    edges = [
        {"source": "Visits", "target": "130 people", "type": "include", "source_chunk_ids": ["c1", "c1"]},
        {"source": "Visits", "target": "Growth", "type": "include", "source_chunk_ids": ["c3", "foreign", "c1"]},
    ]
    reply = AsyncMock(side_effect=[{"items": nodes}, {"items": edges}])
    monkeypatch.setattr(structure, "gen_json", reply)
    chunks = [{"id": f"c{i}", "text": value} for i, value in enumerate(["Visits: 130 people", "Caption", "Growth", "   "], start=1)]
    rows = await structure.compile_structure_from_text(chunks, config, SimpleNamespace(), _Vectors(), "doc", compilation_template_id="contents")
    assert reply.await_count == 2
    for call in reply.await_args_list:
        assert "source_chunk_ids" in call.args[0]
        assert "[CHUNK_ID: c4]" not in call.args[1]
        assert all(f"[CHUNK_ID: {c['id']}]\n{c['text']}\n[END_CHUNK]" in call.args[1] for c in chunks[:3])
    assert "## Known Entities:\n- Visits\n- 130 people\n- Growth" in reply.await_args_list[-1].args[0]
    assert [r["source_chunk_ids"] for r in rows] == [["c1"], ["c1"], ["c3"], ["c1"], ["c3", "c1"]]
    assert all("foreign" not in str(r) and "source_chunk_ids" not in json.loads(r["content_with_weight"]) for r in rows)
    assert all(r["compilation_template_ids"] == ["contents"] for r in rows)
    assert [(r["from_entity_kwd"], r["to_entity_kwd"]) for r in rows[3:]] == [("Visits", "130 people"), ("Visits", "Growth")]


@pytest.mark.parametrize("raw", [None, [], {}, "missing", ["foreign", {"id": "c1"}]])
def test_missing_or_invalid_sources_fall_back_to_this_prompt_only(raw: Any) -> None:
    assert structure._struct_payload_chunk_ids({"source_chunk_ids": raw}, ["c1", "c2"]) == ["c1", "c2"]


async def test_identical_entities_keep_both_sources_without_affecting_their_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    nodes = [{"name": "Mars", "type": "title", "source_chunk_ids": [cid]} for cid in ["a", "b"]]
    monkeypatch.setattr(structure, "_struct_extract_hypergraph", AsyncMock(side_effect=[([n], []) for n in nodes]))
    inputs = [{"id": cid, "text": "Mars"} for cid in ("a", "b")]
    rows = []
    for item in inputs:
        rows.extend(await structure.compile_structure_from_text([item], {"kind": "page_index"}, SimpleNamespace(max_length=4096), _Vectors(), "doc", compilation_template_id="id"))
    assert len(rows) == 2 and rows[0]["id"] == rows[1]["id"]
    merged, _ = await structure.prepare_structure_merge(rows, None, _Vectors())
    assert len(merged) == 1 and merged[0]["source_chunk_ids"] == ["a", "b"]


async def test_tree_embedding_mismatch_preserves_workspace_and_tenant_scope() -> None:
    store = CompilationStore("tenant", "kb", [], [{"id": "old"}])
    graph = {"entities": [{"name": "a", "source_chunk_ids": ["one"]}], "relations": []}

    class Partial:
        def encode(self, texts: list[str]) -> tuple[list[list[float]], int]:
            return [], len(texts)

    with store.activate():
        with pytest.raises(PermissionError):
            await structure._struct_upsert_tree_graph_rows(graph, "other", "kb", "doc", _Vectors(), "tree1")
        with pytest.raises(ValueError, match="Incomplete structure embedding"):
            await structure._struct_upsert_tree_graph_rows(graph, "tenant", "kb", "doc", Partial(), "tree1")
        with pytest.raises(ValueError, match="Empty tree graph"):
            await structure._struct_upsert_tree_graph_rows({"entities": [], "relations": []}, "tenant", "kb", "doc", _Vectors(), "tree1")
        assert store.rows == {"old": {"id": "old"}}
        for key in ("tree1", "tree2"):
            await structure._struct_upsert_tree_graph_rows(graph, "tenant", "kb", "doc", _Vectors(), key)
        assert len(store.rows) == 3
        assert {r["compilation_template_ids"][0] for r in store.rows.values() if r["id"] != "old"} == {"tree1", "tree2"}


@pytest.mark.parametrize(("window", "output", "width"), [(300, 0, 2), (900, 100, 2), (0, 50, 6), (0, 0, 6), (25, 10, 1)])
def test_compilation_batches_respect_context_and_output_independently(monkeypatch: pytest.MonkeyPatch, window: int, output: int, width: int) -> None:
    monkeypatch.setattr(structure, "num_tokens_from_string", lambda text: 10)
    monkeypatch.setattr(structure, "knowledge_compile_gen_conf", lambda chat: {"max_completion_tokens": output})
    chat = SimpleNamespace(max_length=window)
    pending = {str(i): [_row(f"incoming {i}")] for i in range(6)}
    survivors = {key: _row(f"existing {key}") for key in pending}
    batches = structure._merge_batches(pending, survivors, chat)
    assert [len(batch) for batch in batches] == [width] * (6 // width)
    assert [row["id"] for batch in batches for row, _ in batch] == [row["id"] for row in survivors.values()]
    assert not any(pending.values())


async def test_compilation_judgments_split_and_update_survivors_between_rounds(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = SimpleNamespace(max_length=300, model_config={"llm_name": "deepseek-v4-flash"})
    assert structure._merge_limits(chat) == (60, 6553)
    monkeypatch.setattr(structure, "num_tokens_from_string", lambda text: 10)
    seen = []

    async def judge(system: str, prompt: str, model: Any, gen_conf: dict[str, Any]) -> dict[str, Any]:
        assert gen_conf["max_completion_tokens"] == 32768
        payload = json.loads(prompt)
        assert len(payload) == 1 and len(payload[0]["incoming"]) == 2
        seen.append(payload[0]["existing"]["name"])
        return {"groups": [{"group_id": "0", "duplicate_indices": [0, 1], "merged": {"name": f"round {len(seen)}"}}]}

    monkeypatch.setattr(structure, "gen_json", judge)
    old = _row("start")
    stage = CompilationStore("t", "kb", [], [old])
    embedding = _Vectors()
    with stage.activate():
        stats = await structure.merge_compiled_structures([_row(f"in {i}") for i in range(4)], chat, embedding, "t", "kb", local_aliases={})
    assert stats["updated"] == 1 and stats["inserted"] == 0
    assert seen == ["start", "round 1"] and embedding.texts == ["round 2"]
    assert stage.rows[old["id"]]["source_chunk_ids"] == ["start", "in 0", "in 1", "in 2", "in 3"]


async def test_compilation_leaf_limits_survive_cancellation_and_multiple_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    from common.asyncio_utils import LoopLocalSemaphore

    gate = LoopLocalSemaphore(1)
    monkeypatch.setattr(structure, "chat_limiter", gate)
    started = asyncio.Event()
    order = []

    class Chat:
        async def async_chat(self, system: str, history: list[dict[str, Any]], **kwargs: Any) -> str:
            order.append(system)
            if system == "hold":
                started.set()
                await asyncio.Event().wait()
            return system

    first, second = [structure.LLMCallPool(1).wrap(Chat(), priority=20) for _ in range(2)]
    async with asyncio.timeout(4):
        blocked = asyncio.create_task(first.async_chat("hold", []))
        await started.wait()
        resumed = asyncio.create_task(second.async_chat("next", []))
        await asyncio.sleep(0)
        assert order == ["hold"] and gate.locked()
        blocked.cancel()
        with pytest.raises(asyncio.CancelledError):
            await blocked
        assert await resumed == "next" and order == ["hold", "next"]
        assert not gate.locked()
        assert not first.pool.active_count and not second.pool.active_count
