"""Original-space Psi construction, bounded cost and incomplete-tree safety."""

import asyncio
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from core.advanced_rag.knowlege_compile import raptor as module
from core.advanced_rag.knowlege_compile.raptor import RecursiveAbstractiveProcessing4TreeOrganizedRetrieval as Raptor


def builder(**kwargs: Any) -> Raptor:
    return Raptor(2, SimpleNamespace(max_length=4096), None, "{cluster_content}", tree_builder="psi", **kwargs)


def test_original_space_cosine_and_bounded_buckets(monkeypatch: pytest.MonkeyPatch) -> None:
    raptor = builder(psi_exact_max_leaves=3, psi_bucket_size=2)
    inputs = [(str(i), np.array([float(i), float(i % 3 + 1)])) for i in range(24)]
    sizes = []
    original = raptor._rank_leaf_pairs

    def ranked(nodes: list[module._PsiTreeNode]) -> np.ndarray:
        sizes.append(len(nodes))
        return original(nodes)

    monkeypatch.setattr(raptor, "_rank_leaf_pairs", ranked)
    root, leaves = raptor._build_psi_structure(inputs)
    assert len(leaves) == 24
    assert max(sizes) <= 3
    assert all(leaf.parent is not None for leaf in leaves)
    assert all(len(node.children) <= 2 for node in raptor._iter_nodes(root))
    leaves = [module._PsiTreeNode(i, embedding=np.asarray(v)) for i, v in enumerate([[10.0, 0.0], [1.0, 0.1], [0.0, 1.0]])]
    assert set(original(leaves)[0]) == {0, 1}


async def test_psi_materializes_without_umap_and_counts_model_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    raptor = builder()
    calls = {"chat": 0, "embedding": 0}

    def no_umap(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Psi must rank in the original embedding space")

    async def chat(*args: Any) -> str:
        calls["chat"] += 1
        return f"summary-{calls['chat']}"

    async def encode(text: str) -> np.ndarray:
        calls["embedding"] += 1
        return np.array([1.0, 0.0])

    monkeypatch.setattr(module.umap, "UMAP", no_umap)
    monkeypatch.setattr(raptor, "_chat", chat)
    monkeypatch.setattr(raptor, "_embedding_encode", encode)
    chunks, layers = await raptor([(str(i), np.array([1.0, float(i)])) for i in range(3)], 0)
    assert layers == [(0, 3), (3, 4), (4, 5)]
    assert len(chunks) == 5 and calls == {"chat": 2, "embedding": 2}


async def test_failed_summary_cannot_be_a_complete_checkpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    raptor = builder()

    async def fail(*args: Any) -> str:
        raise RuntimeError("controlled model failure")

    monkeypatch.setattr(raptor, "_chat", fail)
    with pytest.raises(RuntimeError, match="incomplete"):
        await raptor([("a", np.array([1.0, 0.0])), ("b", np.array([0.0, 1.0]))], 0)


async def test_cancel_drains_psi_children(monkeypatch: pytest.MonkeyPatch) -> None:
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
    task = asyncio.create_task(raptor([("a", np.array([1.0, 0.0])), ("b", np.array([0.0, 1.0]))], 0))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert drained.is_set()


@pytest.mark.parametrize(("count", "limit"), [(0, 64), (1, 64), (4, 0), (4, 1)])
def test_gmm_single_cluster_without_fit(monkeypatch: pytest.MonkeyPatch, count: int, limit: int) -> None:
    def no_fit(**kwargs: Any) -> None:
        pytest.fail("No GMM fit is needed with at most one candidate")

    monkeypatch.setattr(module, "GaussianMixture", no_fit)
    raptor = Raptor(limit, None, None, "")
    optimal = raptor._get_optimal_clusters(np.ones((count, 2)), 0)
    assert type(optimal) is int and optimal == 1


@pytest.mark.parametrize(("count", "limit", "upper"), [(4, 3, 3), (3, 64, 3), (2, 2, 2)])
def test_gmm_inclusive_upper_bound(monkeypatch: pytest.MonkeyPatch, count: int, limit: int, upper: int) -> None:
    tested = []

    class GMM:
        def __init__(self, n_components: int, random_state: int, **kwargs: Any) -> None:
            self.n = n_components
            tested.append(n_components)

        def fit(self, values: np.ndarray) -> None:
            pass

        def bic(self, values: np.ndarray) -> float:
            return -float(self.n)

    monkeypatch.setattr(module, "GaussianMixture", GMM)
    optimal = Raptor(limit, None, None, "")._get_optimal_clusters(np.ones((count, 2)), 0)
    assert type(optimal) is int and optimal == upper
    assert tested == list(range(1, upper + 1))


@pytest.mark.parametrize(("limit", "widths"), [(1, [4, 1]), (2, [4, 2, 1]), (64, [4, 1])])
async def test_gmm_layers_reach_one_summary(monkeypatch: pytest.MonkeyPatch, limit: int, widths: list[int]) -> None:
    raptor = Raptor(limit, SimpleNamespace(max_length=4096), None, "{cluster_content}", small_layer_collapse=2)
    fits = []
    mixture = module.GaussianMixture

    def record_fit(**kwargs: Any) -> Any:
        model = mixture(**kwargs)
        fits.append((model.n_components, model.covariance_type, model.reg_covar))
        return model

    async def chat(system: str, history: list[dict[str, str]], config: dict[str, Any]) -> str:
        return history[0]["content"]

    async def encode(text: str) -> np.ndarray:
        return np.ones(2)

    # Isolate dimensionality reduction. Use real BIC, posterior probabilities and summary layers.
    reduced = np.array([[0, 0], [1, 1], [10, 10], [11, 11]], dtype=np.float32)
    monkeypatch.setattr(module.umap.UMAP, "fit_transform", lambda self, vectors: reduced)
    monkeypatch.setattr(module, "GaussianMixture", record_fit)
    monkeypatch.setattr(raptor, "_chat", chat)
    monkeypatch.setattr(raptor, "_embedding_encode", encode)
    chunks, layers = await raptor([(str(i), v) for i, v in enumerate(reduced)], 0)
    assert [end - start for start, end in layers] == widths
    assert sorted(chunks[-1][0].splitlines()) == ["0", "1", "2", "3"]
    if limit == 2:
        assert fits == [(1, "diag", 1e-4), (2, "diag", 1e-4), (2, "diag", 1e-4)]
    if limit == 64:
        assert fits[-1] == (4, "diag", 1e-4)


async def test_gmm_cancel_during_selection_stops_before_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    raptor = Raptor(3, None, None, "", small_layer_collapse=2)
    checks = iter([False, False, True])
    monkeypatch.setattr(module, "has_canceled", lambda task_id: next(checks))
    monkeypatch.setattr(module.umap.UMAP, "fit_transform", lambda self, vectors: np.asarray(vectors))
    with pytest.raises(module.TaskCanceledException, match="cancel-gmm"):
        await raptor([(str(i), np.array([float(i)])) for i in range(3)], 0, task_id="cancel-gmm")


async def test_gmm_cancel_during_dispatch_drains_scheduled_summaries(monkeypatch: pytest.MonkeyPatch) -> None:
    raptor = Raptor(2, None, None, "", small_layer_collapse=2)
    reduced = np.array([[0.0], [0.001], [10.0], [10.001]])
    monkeypatch.setattr(module.umap.UMAP, "fit_transform", lambda self, vectors: reduced)
    # Layer start, BIC 1 and 2, first and second cluster.
    checks = iter([False, False, False, False, True])
    monkeypatch.setattr(module, "has_canceled", lambda task_id: next(checks))
    initial = asyncio.all_tasks()
    with pytest.raises(module.TaskCanceledException, match="cancel-dispatch"):
        await raptor([(str(i), v) for i, v in enumerate(reduced)], 0, task_id="cancel-dispatch")
    assert not asyncio.all_tasks() - initial


def test_ahc_obeys_max_cluster() -> None:
    raptor = builder()
    labels = raptor._get_clusters_ahc(np.asarray([[0, 0], [0.1, 0.1], [10, 10], [10.1, 10.1]]))
    assert len(set(labels)) == 2
    raptor._max_cluster = 1
    assert set(raptor._get_clusters_ahc(np.asarray([[0, 0], [1, 1], [10, 10]]))) == {0}


async def test_empty_model_summary_fails_before_embedding(monkeypatch: pytest.MonkeyPatch) -> None:
    raptor = builder()

    async def empty(*args: Any) -> str:
        return "   "

    async def no_embedding(*args: Any) -> np.ndarray:
        pytest.fail("An empty summary must not consume an embedding call")

    monkeypatch.setattr(raptor, "_chat", empty)
    monkeypatch.setattr(raptor, "_embedding_encode", no_embedding)
    with pytest.raises(RuntimeError, match="incomplete"):
        await raptor([("a", np.array([1.0, 0.0])), ("b", np.array([0.0, 1.0]))], 0)


@pytest.mark.parametrize(("size", "expected"), [(3, 2), (33, 16), (10000, 100)])
def test_umap_neighborhood_is_bounded(monkeypatch: pytest.MonkeyPatch, size: int, expected: int) -> None:
    def reduce(reducer: Any, vectors: np.ndarray) -> np.ndarray:
        assert reducer.n_neighbors == expected
        return vectors

    raptor = builder()
    monkeypatch.setattr(module.umap.UMAP, "fit_transform", reduce)
    monkeypatch.setattr(raptor, "_get_optimal_clusters", lambda *a, **kw: 1)
    assert raptor.clustering(np.ones((size, 2)), 42) == (1, [0] * size)


@pytest.mark.parametrize("size", [2, 3, 8, 9])
async def test_small_layer_collapses_once_with_sources(monkeypatch: pytest.MonkeyPatch, size: int) -> None:
    from unittest.mock import AsyncMock, Mock

    raptor = Raptor(4, None, None, "")
    cluster = Mock(return_value=(2, [i % 2 for i in range(size)]))
    summarize = AsyncMock(return_value=("parent", np.array([0.5, 0.5])))
    monkeypatch.setattr(raptor, "clustering", cluster)
    monkeypatch.setattr(raptor, "_summarize_texts", summarize)
    chunks = [(str(i), np.array([i, 1]), [f"doc-{i}"]) for i in range(size)]
    rows, layers = await raptor(chunks, 0)
    assert set(rows[-1][2]) == {f"doc-{i}" for i in range(size)}
    assert [end - start for start, end in layers] == ([9, 2, 1] if size == 9 else [size, 1])
    assert cluster.call_count == int(size == 9)
    assert summarize.await_count == (3 if size == 9 else 1)
    if size <= 8:
        assert summarize.await_args.args[0] == [str(i) for i in range(size)]
