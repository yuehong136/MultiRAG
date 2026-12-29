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
            assert kwargs["tree_builder"] == "psi"
            assert kwargs["clustering_method"] == "ahc"
            assert kwargs["psi_exact_max_leaves"] == 128
            assert kwargs["psi_bucket_size"] == 64

        async def __call__(self, inputs: list[tuple[str, np.ndarray, str]], *args: Any) -> tuple[list[tuple[Any, ...]], list[tuple[int, int]]]:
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
            "max_token": 32,
            "threshold": 0.1,
            "tree_builder": "psi",
            "clustering_method": "ahc",
            "psi_exact_max_leaves": 128,
            "psi_bucket_size": 64,
            "ext": {"tree_builder": "raptor", "clustering_method": "gmm", "psi_exact_max_leaves": 256, "psi_bucket_size": 128},
        }
    }
    chunks, tokens, previous = await task_executor.run_raptor_for_kb({"id": "task", "tenant_id": "tenant", "kb_id": "kb", "name": "source.txt"}, config, None, None, dimension, doc_ids=["doc"])
    assert len(chunks) == 1 and tokens > 0 and previous == {"doc": {}}
    assert chunks[0][vector_field] == [0.2] * dimension
    assert chunks[0]["extra"] == {"raptor_method": "psi", "raptor_clustering_method": "ahc", "source_chunk_ids": ["0", "1"]}
    prepared = task_executor._prepare_raptor_chunks(chunks, {"fields": []})
    assert prepared[0]["extra"] == chunks[0]["extra"]
    assert isinstance(prepared[0]["extra"], dict) and prepared[0]["extra"] is not chunks[0]["extra"]
    assert rows == original


def test_worker_ignores_retired_wrappers_and_checks_the_direct_method() -> None:
    config = {"ext": {"tree_builder": "psi", "clustering_method": "ahc"}}
    assert task_executor.get_raptor_tree_builder(config) == "raptor"
    assert task_executor.get_raptor_clustering_method(config) == "gmm"
    with pytest.raises(ValueError, match="tree builder"):
        task_executor.get_raptor_tree_builder({**config, "tree_builder": "invalid"})
    with pytest.raises(ValueError, match="clustering method"):
        task_executor.get_raptor_clustering_method({**config, "clustering_method": "invalid"})
