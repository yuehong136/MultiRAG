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


def test_nav_round_trip_preserves_document_identity() -> None:
    rows = [(doc_id, dataset_nav._format_line(doc_id, text)) for doc_id, text in [("a" * 32, "甲"), ("b" * 32, "乙")]]
    assert dataset_nav._parse_existing_lines(dataset_nav._render_md(rows)) == rows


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
