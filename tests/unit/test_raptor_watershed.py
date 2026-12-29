"""Ordered adjacency, bounded concurrency and incomplete-tree safety."""

import asyncio
from itertools import pairwise
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from core.advanced_rag.knowlege_compile import raptor as module
from core.advanced_rag.knowlege_compile.raptor import RecursiveAbstractiveProcessing4TreeOrganizedRetrieval as Raptor


def builder(**kwargs: Any) -> Raptor:
    return Raptor(SimpleNamespace(max_length=4096), None, "{cluster_content}", **kwargs)


async def test_failed_summary_cannot_be_a_complete_checkpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    raptor = builder()

    async def fail(*args: Any) -> str:
        raise RuntimeError("controlled model failure")

    monkeypatch.setattr(raptor, "_chat", fail)
    with pytest.raises(RuntimeError, match="incomplete"):
        await raptor([("a", np.array([1.0, 0.0])), ("b", np.array([0.0, 1.0]))])


async def test_cancel_drains_summary_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    raptor = builder()
    started = asyncio.Event()
    drained = asyncio.Event()

    async def blocking(*args: Any) -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            drained.set()
        return "unreachable"

    monkeypatch.setattr(raptor, "_chat", blocking)
    task = asyncio.create_task(raptor([("a", np.array([1.0, 0.0])), ("b", np.array([0.0, 1.0]))]))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert drained.is_set()


async def test_empty_model_summary_fails_before_embedding(monkeypatch: pytest.MonkeyPatch) -> None:
    raptor = builder()

    async def empty(*args: Any) -> str:
        return "   "

    async def no_embedding(*args: Any) -> np.ndarray:
        pytest.fail("An empty summary must not consume an embedding call")

    monkeypatch.setattr(raptor, "_chat", empty)
    monkeypatch.setattr(raptor, "_embedding_encode", no_embedding)
    with pytest.raises(RuntimeError, match="incomplete"):
        await raptor([("a", np.array([1.0, 0.0])), ("b", np.array([0.0, 1.0]))])


@pytest.mark.parametrize("size", [2, 3, 8, 9])
async def test_small_layer_collapses_once_with_sources(monkeypatch: pytest.MonkeyPatch, size: int) -> None:
    from unittest.mock import AsyncMock, Mock

    raptor = Raptor(None, None)
    cluster = Mock(return_value=(2, [i % 2 for i in range(size)]))
    summarize = AsyncMock(return_value=("parent", np.array([0.5, 0.5])))
    monkeypatch.setattr(raptor, "clustering", cluster)
    monkeypatch.setattr(raptor, "_summarize_texts", summarize)
    chunks = [(str(i), np.array([i, 1]), [f"doc-{i}"]) for i in range(size)]
    rows, layers = await raptor(chunks)
    assert set(rows[-1][2]) == {f"doc-{i}" for i in range(size)}
    assert [end - start for start, end in layers] == ([9, 2, 1] if size == 9 else [size, 1])
    assert cluster.call_count == int(size == 9)
    assert summarize.await_count == (3 if size == 9 else 1)
    if size <= 8:
        assert summarize.await_args.args[0] == [str(i) for i in range(size)]


@pytest.mark.parametrize("n", [3, 4, 5, 6, 7, 8, 9, 17, 100])
@pytest.mark.parametrize("ratio", [0.0, 0.1, 0.5, 1.0])
@pytest.mark.parametrize("threshold", [0.0, 0.3, 1.0])
def test_adjacent_groups_match_reference(n: int, ratio: float, threshold: float) -> None:
    vectors = np.random.default_rng(n).normal(size=(n, 4))
    norm = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)
    links = [float(np.dot(x, y)) for x, y in pairwise(norm)]
    rank = (n - 2) * min(99, max(1, round(threshold * 100))) / 100
    ordered = sorted(links)
    limit = ordered[int(rank)] + (rank - int(rank)) * (ordered[int(rank) + 1] - ordered[int(rank)])
    expected = [i + 1 for i, v in enumerate(links) if v < limit]
    cap = max(1, round(n * ratio))
    if len(expected) >= cap:
        expected = [i + 1 for i, v in enumerate(links) if v < ordered[cap - 1]]
    count, labels = builder(clustering_ratio=ratio, clustering_threshold=threshold).clustering(vectors)
    assert count == 1 + len(expected) <= cap
    assert labels == [sum(boundary <= i for boundary in expected) for i in range(n)]


async def test_no_progress_cannot_publish(monkeypatch: pytest.MonkeyPatch) -> None:
    instance = builder(small_layer_collapse=1)
    monkeypatch.setattr(instance, "clustering", lambda *_: (3, [0, 1, 2]))
    with pytest.raises(RuntimeError, match="did not reduce"):
        await instance([(str(i), np.ones(2)) for i in range(3)])


async def test_flat_groups_keep_source_order_and_equal_text(monkeypatch: pytest.MonkeyPatch) -> None:
    instance = builder(small_layer_collapse=2)
    second = asyncio.Event()

    async def summarize(texts: list[str], *_args: Any) -> tuple[str, np.ndarray]:
        if texts[0] == "a":
            await asyncio.wait_for(second.wait(), 3)
        if texts[0] == "b":
            second.set()
        return "Same title\nSame body", np.ones(2)

    monkeypatch.setattr(instance, "_summarize_texts", summarize)
    rows, layers = await instance([("a" if i < 3 else "b", np.eye(2)[i // 3], str(i)) for i in range(6)])
    assert layers == [(0, 6), (6, 8), (8, 9)]
    assert rows[6][2:] == (["0", "1", "2"], "Same title")
    assert rows[7][2:] == (["3", "4", "5"], "Same title")
    assert rows[8][2:] == ([str(i) for i in range(6)], "Same title")


async def test_failure_drains_parallel_summaries(monkeypatch: pytest.MonkeyPatch) -> None:
    instance = builder(small_layer_collapse=2)
    ready = asyncio.Event()
    drained = asyncio.Event()

    async def summarize(texts: list[str], *_args: Any) -> tuple[str, np.ndarray]:
        if texts[0] == "a":
            await asyncio.wait_for(ready.wait(), 3)
            raise module.TaskCanceledException("cancelled")
        ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            drained.set()
        raise AssertionError

    monkeypatch.setattr(instance, "_summarize_texts", summarize)
    with pytest.raises(module.TaskCanceledException):
        await instance([("a" if i < 3 else "b", np.eye(2)[i // 3], str(i)) for i in range(6)])
    assert drained.is_set()
