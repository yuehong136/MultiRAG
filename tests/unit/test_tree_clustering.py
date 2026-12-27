"""Source order and cosine segmentation in compiled trees."""

import asyncio
from typing import Any

import numpy as np
import pytest

from core.advanced_rag.knowlege_compile import raptor as module
from core.advanced_rag.knowlege_compile.raptor import RecursiveAbstractiveProcessing4TreeOrganizedRetrieval as Raptor


def build(**kwargs: Any) -> Raptor:
    return Raptor(8, None, None, "", clustering_method="ahc", small_layer_collapse=2, **kwargs)


def test_adjacent_boundary_is_ordered_bounded_and_never_reassigns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module.umap, "UMAP", lambda **kwargs: pytest.fail("tree should use original vectors"))
    raptor = build()
    assert raptor.clustering(np.empty((0, 2)), 0) == (0, [])
    assert raptor.clustering(np.zeros((1, 2)), 0) == (1, [0])
    assert raptor.clustering(np.eye(2), 0) == (1, [0, 0])
    assert raptor.clustering(np.zeros((5, 2)), 0) == (1, [0] * 5)
    vectors = np.array([[2, 0], [1, 0], [1, 0], [0, 1], [0, 4], [0, 2], [1, 0], [3, 0], [1, 0]])
    assert raptor.clustering(vectors, 123) == (3, [0, 0, 0, 1, 1, 1, 2, 2, 2])
    assert Raptor(2, None, None, "", clustering_method="ahc").clustering(vectors, 123) == (2, [0, 0, 0, 1, 1, 1, 1, 1, 1])
    assert build(cluster_percentile=0).clustering(vectors, 123) == (1, [0] * 9)
    with pytest.raises(ValueError):
        build(cluster_percentile=101)
    monkeypatch.setattr(module, "has_canceled", lambda _: True)
    with pytest.raises(module.TaskCanceledException):
        raptor.clustering(vectors, 0, "cancel")


async def test_delayed_first_summary_cannot_reorder_the_next_layer(monkeypatch: pytest.MonkeyPatch) -> None:
    raptor = build()
    vectors = np.array([[2, 0], [1, 0], [1, 0], [0, 1], [0, 4], [0, 2]])
    release = asyncio.Event()

    async def summarize(texts: list[str], *_args: Any) -> tuple[str, np.ndarray]:
        if texts[0] == "0":
            await release.wait()
        elif texts[0] == "3":
            release.set()
        else:
            assert texts == ["012", "345"]
        return "".join(texts), np.ones(2)

    monkeypatch.setattr(raptor, "_summarize_texts", summarize)
    tree = await raptor([(str(i), vec, [str(i)]) for i, vec in enumerate(vectors)], 0, is_tree=True)
    assert isinstance(tree, dict) and tree["title"] == "012345"
    assert [node["source_chunk_ids"] for node in tree["children"]] == [["0", "1", "2"], ["3", "4", "5"]]
