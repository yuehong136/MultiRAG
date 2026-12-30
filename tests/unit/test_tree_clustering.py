"""Source order and cosine segmentation in compiled trees."""

import asyncio
from typing import Any

import numpy as np
import pytest

from core.advanced_rag.knowlege_compile import raptor as module
from core.advanced_rag.knowlege_compile.raptor import RecursiveAbstractiveProcessing4TreeOrganizedRetrieval as Raptor


def build(**kwargs: Any) -> Raptor:
    return Raptor(None, None, small_layer_collapse=2, **kwargs)


def test_adjacent_boundary_is_ordered_bounded_and_never_reassigns(monkeypatch: pytest.MonkeyPatch) -> None:
    raptor = build()
    assert raptor.clustering(np.empty((0, 2))) == (0, [])
    assert raptor.clustering(np.zeros((1, 2))) == (1, [0])
    assert raptor.clustering(np.eye(2)) == (1, [0, 0])
    assert raptor.clustering(np.zeros((5, 2))) == (1, [0] * 5)
    vectors = np.array([[2, 0], [1, 0], [1, 0], [0, 1], [0, 4], [0, 2], [1, 0], [3, 0], [1, 0]])
    assert raptor.clustering(vectors) == (3, [0, 0, 0, 1, 1, 1, 2, 2, 2])
    assert build(clustering_ratio=0.25).clustering(vectors) == (1, [0] * 9)  # tied lowest links
    assert build(clustering_threshold=0).clustering(vectors) == (1, [0] * 9)
    with pytest.raises(ValueError):
        build(clustering_threshold=1.01)
    monkeypatch.setattr(module, "has_canceled", lambda _: True)
    with pytest.raises(module.TaskCanceledException):
        raptor.clustering(vectors, "cancel")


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
    tree = await raptor([(str(i), vec, [str(i)]) for i, vec in enumerate(vectors)], is_tree=True)
    assert isinstance(tree, dict) and tree["title"] == "012345"
    assert [node["source_chunk_ids"] for node in tree["children"]] == [["0", "1", "2"], ["3", "4", "5"]]


def test_compiled_watershed_order_ties_and_invalid_vectors() -> None:
    angles = np.r_[0.0, np.cumsum(np.arccos([0.2, 0.4, 0.6, 0.8]))]
    vectors = np.column_stack([np.cos(angles), np.sin(angles)]) * np.arange(1, 6)[:, None]
    assert build(clustering_threshold=0.5, clustering_ratio=1)._watershed(vectors) == [(0, 1), (1, 2), (2, 5)]
    assert build(clustering_threshold=0.5, clustering_ratio=0.5)._watershed(vectors) == [(0, 1), (1, 5)]
    assert build()._watershed(np.zeros((5, 2))) == [(0, 5)]
    assert build()._watershed(np.eye(2)) == [(0, 2)]
    for bad in (np.array([[1, np.inf]]), np.empty((3, 0))):
        with pytest.raises(ValueError, match="source vectors"):
            build()._watershed(bad)
    with pytest.raises(ValueError, match="clustering_ratio"):
        build(clustering_ratio=-1)


async def test_compiled_tree_preserves_distinct_sources_and_rejects_partial_root(monkeypatch: pytest.MonkeyPatch) -> None:
    tree = build()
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
    root = await tree(chunks, is_tree=True)
    assert isinstance(root, dict) and root["title"] == "Root"
    assert [(c["title"], c["source_chunk_ids"]) for c in root["children"]] == [("Title", ["a"]), ("Title", ["b"])]
    fail_root = True
    with pytest.raises(RuntimeError, match="root summary"):
        await tree(chunks, is_tree=True)
    monkeypatch.setattr(module, "has_canceled", lambda _: True)
    with pytest.raises(module.TaskCanceledException):
        await tree(chunks, task_id="cancel", is_tree=True)


async def test_compiled_tree_uses_model_window_and_cleans_retried_titles(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    chat = AsyncMock(side_effect=["**ERROR**", " ", "<think>hidden</think>Title\nBodyFor the content length reason, it stopped, continue?"])
    model = SimpleNamespace(llm_name="registered", max_length=1024, async_chat=chat)
    tree = Raptor(model, None, "Read {cluster_content}")
    monkeypatch.setattr(module, "get_llm_cache", lambda *_: None)
    monkeypatch.setattr(module, "set_llm_cache", lambda *_: None)
    monkeypatch.setattr(module, "num_tokens_from_string", lambda _: 8)
    monkeypatch.setattr(module, "truncate", lambda text, limit: f"{text}/{limit}")
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    embedding = AsyncMock(return_value=np.ones(2))
    monkeypatch.setattr(tree, "_embedding_encode", embedding)
    result = await tree._summarize_texts(["first", "second"])
    assert result is not None and result[0] == "Title\nBody"
    assert chat.await_count == 3
    system, history, config = chat.await_args.args
    assert "title" in system and "512 tokens" in system and history[0]["content"] == "Read first/250\nsecond/250" and config == {}
    embedding.assert_awaited_once_with("Title\nBody")

    model.llm_name = "deepseek-v4"
    chat.side_effect = ["Title\\nBody"]
    await tree._summarize_texts(["source"])
    assert chat.await_args.args[2] == {"max_completion_tokens": 32768, "extra_body": {"thinking": {"type": "disabled"}}}
    model.max_length = 256
    with pytest.raises(ValueError, match="context too small"):
        await tree._summarize_texts(["source"])
    assert chat.await_count == 4
