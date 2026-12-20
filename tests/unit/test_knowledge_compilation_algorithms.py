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
    rows = [("a" * 32, "甲"), ("b" * 32, "乙")]
    assert dataset_nav._parse_existing_lines(dataset_nav._render_md(rows)) == rows
