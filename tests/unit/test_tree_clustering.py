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


def test_compiled_watershed_order_ties_and_invalid_vectors() -> None:
    angles = np.r_[0.0, np.cumsum(np.arccos([0.2, 0.4, 0.6, 0.8]))]
    vectors = np.column_stack([np.cos(angles), np.sin(angles)]) * np.arange(1, 6)[:, None]
    assert Raptor._watershed(vectors, 2) == [(0, 1), (1, 2), (2, 5)]
    assert Raptor._watershed(vectors, 4) == [(0, 1), (1, 5)]
    assert Raptor._watershed(np.zeros((5, 2)), 4) == [(0, 5)]
    assert Raptor._watershed(np.eye(2), 4) == [(0, 1), (1, 2)]
    for bad in (np.array([[1, np.inf]]), np.empty((3, 0))):
        with pytest.raises(ValueError, match="source vectors"):
            Raptor._watershed(bad, 4)
    with pytest.raises(ValueError, match="tree_order"):
        build(tree_order=17)


async def test_compiled_tree_preserves_distinct_sources_and_rejects_partial_root(monkeypatch: pytest.MonkeyPatch) -> None:
    tree = build(tree_order=4)
    chunks = [("first", np.asarray([1, 0]), ["a"]), ("second", np.asarray([0, 1]), ["b"])]
    ready = asyncio.Event()
    fail_root = False

    async def summarize(texts: list[str], *_args: Any) -> tuple[str, np.ndarray] | None:
        if texts == ["first"]:
            await asyncio.wait_for(ready.wait(), 3)
        elif texts == ["second"]:
            ready.set()
        else:
            assert texts == ["Title\nfirst", "Title\nsecond"]
            if fail_root:
                return None
            return "Root\nsummary", np.ones(2)
        return "Title\n" + texts[0], np.ones(2)

    monkeypatch.setattr(tree, "_summarize_texts", summarize)
    root = await tree(chunks, 0, is_tree=True)
    assert isinstance(root, dict) and root["title"] == "Root"
    assert [(c["title"], c["source_chunk_ids"]) for c in root["children"]] == [("Title", ["a"]), ("Title", ["b"])]
    fail_root = True
    with pytest.raises(RuntimeError, match="root summary"):
        await tree(chunks, 0, is_tree=True)
    monkeypatch.setattr(module, "has_canceled", lambda _: True)
    with pytest.raises(module.TaskCanceledException):
        await tree(chunks, 0, task_id="cancel", is_tree=True)


async def test_compiled_tree_uses_model_window_and_cleans_retried_titles(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    chat = AsyncMock(side_effect=["**ERROR**", " ", "<think>hidden</think>Title\nBodyFor the content length reason, it stopped, continue?"])
    model = SimpleNamespace(llm_name="registered", max_length=1024, async_chat=chat)
    tree = Raptor(4, model, None, "Read {cluster_content}", tree_order=4, max_token=1)
    monkeypatch.setattr(module, "get_llm_cache", lambda *_: None)
    monkeypatch.setattr(module, "set_llm_cache", lambda *_: None)
    monkeypatch.setattr(module, "truncate", lambda text, limit: f"{text}/{limit}")
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    embedding = AsyncMock(return_value=np.ones(2))
    monkeypatch.setattr(tree, "_embedding_encode", embedding)
    result = await tree._summarize_texts(["first", "second"])
    assert result is not None and result[0] == "Title\nBody"
    assert chat.await_count == 3
    system, history, config = chat.await_args.args
    assert "title" in system and history[0]["content"] == "Read first/256\nsecond/256" and config == {"max_tokens": 512}
    embedding.assert_awaited_once_with("Title\nBody")
