from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from core.advanced_rag.knowlege_compile import dataset_nav, wiki
from core.advanced_rag.knowlege_compile.raptor import RecursiveAbstractiveProcessing4TreeOrganizedRetrieval as Raptor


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
