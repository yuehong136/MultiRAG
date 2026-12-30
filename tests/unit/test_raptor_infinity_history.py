"""RAPTOR consumes native Infinity history without changing snapshot payloads."""

import copy
from typing import Any

import numpy as np
import pytest

from core.advanced_rag.knowlege_compile import raptor as raptor_module
from core.svr import task_executor


@pytest.mark.parametrize(("native_infinity", "dimension"), [(True, 3), (True, 768), (False, 768)])
async def test_generation_uses_backend_history_columns_and_preserves_extra(monkeypatch: pytest.MonkeyPatch, native_infinity: bool, dimension: int) -> None:
    vector_field = f"q_{dimension}_vec" if native_infinity else "vector"
    content_field = "content" if native_infinity else "content_with_weight"
    rows = [{"id": str(i), "doc_id": "doc", content_field: f"source {i}", vector_field: [0.1] * dimension} for i in range(2)]
    original = copy.deepcopy(rows)

    async def history(doc_id: str, *args: Any) -> list[dict[str, Any]]:
        return rows if doc_id == "doc" else []

    class ControlledRaptor:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            assert kwargs["clustering_threshold"] == 0
            assert kwargs["clustering_ratio"] == 1
            assert "tree_builder" not in kwargs and "clustering_method" not in kwargs

        async def __call__(self, inputs: list[tuple[str, np.ndarray, str]], **kwargs: Any) -> tuple[list[tuple[Any, ...]], list[tuple[int, int]]]:
            assert [text for text, _, _ in inputs] == ["source 0", "source 1"]
            source_ids = [item[2] for item in inputs]
            assert source_ids == ["0", "1"]
            assert all(vector.shape == (dimension,) for _, vector, _ in inputs)
            return [*inputs, ("summary", np.full(dimension, 0.2), source_ids, "")], [(0, 2), (2, 3)]

    monkeypatch.setattr(task_executor, "_raptor_history", history)
    monkeypatch.setitem(vars(task_executor.settings), "DOC_ENGINE_INFINITY", native_infinity)
    monkeypatch.setattr(raptor_module, "RecursiveAbstractiveProcessing4TreeOrganizedRetrieval", ControlledRaptor)
    config = {
        "raptor": {
            "scope": "file",
            "prompt": "{cluster_content}",
            "max_token": 512,
            "clustering_threshold": 0,
            "clustering_ratio": 1,
        }
    }
    chunks, tokens, previous = await task_executor.run_raptor_for_kb({"id": "task", "tenant_id": "tenant", "kb_id": "kb", "name": "source.txt"}, config, None, None, dimension, doc_ids=["doc"])
    assert len(chunks) == 1 and tokens > 0 and previous == {"doc": {}}
    assert chunks[0][vector_field] == [0.2] * dimension
    extra = chunks[0]["extra"]
    assert len(extra["raptor_sources"]) == 32
    assert extra == {
        "raptor_method": "raptor",
        "raptor_clustering_method": "watershed",
        "source_chunk_ids": ["0", "1"],
        "raptor_summary_count": 1,
        "raptor_summary_index": 0,
        "raptor_sources": extra["raptor_sources"],
    }
    prepared = task_executor._prepare_raptor_chunks(chunks, {"fields": []})
    assert prepared[0]["extra"] == chunks[0]["extra"]
    assert isinstance(prepared[0]["extra"], dict) and prepared[0]["extra"] is not chunks[0]["extra"]
    assert rows == original


@pytest.mark.parametrize("key", ["ext", "threshold", "tree_builder", "clustering_method", "tree_order", "random_seed", "max_cluster", "psi_bucket_size", "psi_exact_max_leaves"])
async def test_worker_rejects_retired_settings_before_history(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    monkeypatch.setattr(task_executor, "_raptor_history", lambda *_: pytest.fail("invalid options reached history"))
    with pytest.raises(ValueError, match=key):
        await task_executor.run_raptor_for_kb({"id": "task"}, {"raptor": {key: 0}}, None, None, 3, doc_ids=["doc"])
