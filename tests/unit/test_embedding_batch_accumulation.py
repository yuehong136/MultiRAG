"""Batch contracts and measured copied elements on the production entrypoints."""

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest
from sqlalchemy.orm import Session

from common.token_utils import num_tokens_from_string
from core.flow.tokenizer import tokenizer as tokenizer_module
from core.llm.embedding import BuiltinEmbed, DefaultEmbedding
from core.llm.embedding_model.default_embedding import DefaultEmbedding as LegacyDefaultEmbedding
from core.svr import task_executor


class Encoder:
    max_length = 128

    def __init__(self, dtype: str, dim: int = 3) -> None:
        self.dtype = dtype
        self.dim = dim
        self.calls: list[list[str]] = []
        self.outputs: list[np.ndarray] = []

    def encode(self, texts: list[str], **kwargs: Any) -> Any:
        self.calls.append(list(texts))
        vectors = np.array([[float(t) if t.isdigit() else 100.0] * self.dim for t in texts], dtype=self.dtype).reshape(len(texts), self.dim)
        self.outputs.append(vectors)
        return vectors if kwargs.get("convert_to_numpy") else (vectors, len(texts) * 3)


def track_copies(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str]]:
    original = np.concatenate
    copies: list[tuple[int, str]] = []

    def concatenate(arrays: Any, *args: Any, **kwargs: Any) -> np.ndarray:
        result = original(arrays, *args, **kwargs)
        copies.append((sum(a.size for a in arrays), str(result.dtype)))
        return result

    monkeypatch.setattr(np, "concatenate", concatenate)
    return copies


@pytest.mark.parametrize("model_class", [BuiltinEmbed, DefaultEmbedding, LegacyDefaultEmbedding])
@pytest.mark.parametrize("size", [0, 1, 16, 17, 65])
@pytest.mark.parametrize("dtype", ["float32", "float64"])
@pytest.mark.parametrize("dim", [1, 3])
def test_model_batches_preserve_values_shape_dtype_tokens_and_empty(monkeypatch: pytest.MonkeyPatch, model_class: type, size: int, dtype: str, dim: int) -> None:
    model = model_class.__new__(model_class)
    encoder = Encoder(dtype, dim)
    model._model = encoder
    texts = [str(i) for i in range(size)]
    copies = track_copies(monkeypatch)
    actual, tokens = model.encode(texts)
    assert encoder.calls == [texts[i : i + 16] for i in range(0, size, 16)]
    assert tokens == (size * 3 if model_class is BuiltinEmbed else sum(num_tokens_from_string(t) for t in texts))
    if not size:
        assert actual is None
    else:
        assert actual.shape == (size, dim)
        assert actual.dtype == np.dtype(dtype)
        np.testing.assert_array_equal(actual, np.repeat(np.arange(size, dtype=dtype)[:, None], dim, axis=1))
        if size <= 16:
            assert actual is encoder.outputs[0]
    assert copies == ([(size * dim, dtype)] if size > 16 else [])


@pytest.mark.parametrize("size", [0, 1, 2, 5])
@pytest.mark.parametrize("dtype", ["float32", "float64"])
@pytest.mark.parametrize("dim", [1, 3])
async def test_tokenizer_weights_title_per_row_and_preserves_chunk_order(monkeypatch: pytest.MonkeyPatch, db: Session, size: int, dtype: str, dim: int) -> None:
    encoder = Encoder(dtype, dim)
    monkeypatch.setattr(tokenizer_module, "db_connection", lambda: nullcontext(db))
    monkeypatch.setattr(tokenizer_module, "get_tenant_default_model_by_type", lambda *a: {})
    monkeypatch.setattr(tokenizer_module, "LLMBundle", lambda *a: encoder)
    monkeypatch.setattr(tokenizer_module.settings, "EMBEDDING_BATCH_SIZE", 2)
    tokenizer = tokenizer_module.Tokenizer.__new__(tokenizer_module.Tokenizer)
    tokenizer._param = tokenizer_module.TokenizerParam()
    tokenizer._canvas = SimpleNamespace(_tenant_id="tenant", _kb_id=None)
    tokenizer.callback = lambda *a, **k: None
    chunks = [{"text": str(i)} for i in range(size)] + [{"text": "  "}]
    copies = track_copies(monkeypatch)
    actual, tokens = await tokenizer._embedding("title", chunks)
    assert actual is chunks
    assert tokens == (size + 1) * 3 if size else tokens == 0
    assert "q_3_vec" not in chunks[-1] and "q_1_vec" not in chunks[-1]
    for i, chunk in enumerate(chunks[:-1]):
        expected = [10 + 0.9 * i] * dim
        np.testing.assert_allclose(chunk[f"q_{len(expected)}_vec"], expected)
    assert copies == ([(size * dim, dtype)] if size > 2 else [])
    assert encoder.calls == ([["title"]] + [[str(i) for i in range(j, min(size, j + 2))] for j in range(0, size, 2)] if size else [])


@pytest.mark.parametrize("size", [0, 1, 2, 5])
@pytest.mark.parametrize("dtype", ["float32", "float64"])
async def test_classic_task_batch_order_weighting_and_copies(monkeypatch: pytest.MonkeyPatch, size: int, dtype: str) -> None:
    encoder = Encoder(dtype)
    monkeypatch.setattr(task_executor.settings, "EMBEDDING_BATCH_SIZE", 2)
    docs = [{"docnm_kwd": "title", "content_with_weight": str(i)} for i in range(size)]
    progress: list[dict[str, Any]] = []
    copies = track_copies(monkeypatch)
    tokens = await task_executor.embedding(docs, encoder, {"filename_embd_weight": 0.25}, lambda **k: progress.append(k))
    assert tokens == (size + 1) * 3 if size else tokens == 0
    assert len(progress) == (size + 1) // 2
    for i, doc in enumerate(docs):
        np.testing.assert_allclose(doc["vector"], [25 + 0.75 * i] * 3)
        assert doc["vector"] == doc["q_3_vec"]
    assert copies == ([(size * 3, dtype)] if size > 2 else [])
    if not size:
        assert encoder.calls == []


async def test_classic_embedding_normalizes_blank_inputs_without_losing_positions(monkeypatch: pytest.MonkeyPatch) -> None:
    class RejectBlankEncoder(Encoder):
        def encode(self, texts: list[str], **kwargs: Any) -> Any:
            assert all(text.strip() for text in texts), "Provider rejects blank embedding inputs"
            return super().encode(texts, **kwargs)

    encoder = RejectBlankEncoder("float32")
    monkeypatch.setattr(task_executor.settings, "EMBEDDING_BATCH_SIZE", 2)
    contents = [
        "0",
        "",
        " \t\n",
        "\u00a0\u2003\u3000",
        "<table><tr><td></td></tr></table>",
        "<table><caption>\n</caption><tr><th>\t</th><td>\u2003</td></tr></table>",
        "  42  ",
        "<table><tr><td>73</td></tr></table>",
        "8",
        "fallback",
    ]
    expected = ["0", "None", "None", "None", "None", "None", "  42  ", "   73   ", "8", "None"]
    docs = [{"docnm_kwd": "title", "content_with_weight": content} for content in contents]
    # Questions retain their existing priority over content, including blank ones.
    docs[-1]["question_kwd"] = [" \t", "\u3000"]
    progress: list[dict[str, Any]] = []

    tokens = await task_executor.embedding(docs, encoder, {"filename_embd_weight": 0.25}, lambda **kw: progress.append(kw))

    assert encoder.calls == [["title"], *[expected[i : i + 2] for i in range(0, len(expected), 2)]]
    assert tokens == (len(docs) + 1) * 3
    assert len(progress) == 5
    assert [doc["content_with_weight"] for doc in docs] == contents
    for doc, text in zip(docs, expected, strict=True):
        value = float(text) if text.isdigit() else 100.0
        np.testing.assert_allclose(doc["vector"], [25 + 0.75 * value] * 3)
        assert doc["vector"] == doc["q_3_vec"]


@pytest.mark.parametrize("size", [0, 1, 2, 5])
@pytest.mark.parametrize("dtype", ["float32", "float64"])
@pytest.mark.parametrize("model_limit", [0, 1, 10, 128])
async def test_dataflow_batches_reach_index_in_order_with_token_total(monkeypatch: pytest.MonkeyPatch, db: Session, size: int, dtype: str, model_limit: int) -> None:
    from api.db.services.canvas_service import UserCanvasService
    from core.flow.pipeline import Pipeline

    encoder = Encoder(dtype)
    encoder.max_length = model_limit
    monkeypatch.setattr(task_executor.settings, "EMBEDDING_BATCH_SIZE", 2)
    monkeypatch.setattr(UserCanvasService, "get_by_id", lambda *a: SimpleNamespace(user_id="tenant", canvas_category="dataflow_canvas", dsl={}))
    binding = SimpleNamespace(pipeline_id="flow", default_flow="", digest="", parser_config={}, name="document")
    monkeypatch.setattr(db, "execute", Mock(return_value=Mock(one_or_none=lambda: binding)))
    monkeypatch.setattr(Pipeline, "__init__", lambda *a, **k: None)
    monkeypatch.setattr(Pipeline, "__str__", lambda *a: "pipeline")
    monkeypatch.setattr(Pipeline, "run", AsyncMock(return_value={"embedding_token_consumption": 7, "chunks": [{"text": str(i)} for i in range(size)]}))
    monkeypatch.setattr(task_executor.KnowledgebaseService, "get_by_id", lambda *a: SimpleNamespace(tenant_id="tenant", tenant_embd_id=None, embd_id="embedding", name="dataset"))
    monkeypatch.setattr(task_executor, "get_model_config_by_type_and_name", lambda *a: {})
    monkeypatch.setattr(task_executor, "LLMBundle", lambda *a: encoder)
    progress: list[dict[str, Any]] = []
    monkeypatch.setattr(task_executor, "set_progress", lambda *a, **k: progress.append(k))
    monkeypatch.setattr(task_executor, "_persist_pdf_outline_from_storage", AsyncMock())
    monkeypatch.setattr(task_executor, "get_schema", AsyncMock(return_value={}))
    monkeypatch.setattr(task_executor, "record_task_pipeline", lambda *a: None)
    monkeypatch.setattr(db, "get_bind", lambda: None)
    inserted = AsyncMock(return_value=False)
    monkeypatch.setattr(task_executor, "insert_chunks", inserted)
    copies = track_copies(monkeypatch)
    await task_executor.run_dataflow(
        db, {"id": "task", "dataflow_id": "flow", "pipeline_id": "flow", "doc_id": "doc", "kb_id": "kb", "tenant_id": "tenant", "task_type": "dataflow", "name": "document"}
    )
    assert not any(p.get("prog", 0) < 0 for p in progress), progress
    if size:
        chunks = inserted.call_args.args[4]
        assert [c["content_with_weight"] for c in chunks] == [str(i) for i in range(size)]
        np.testing.assert_array_equal([c["q_3_vec"] for c in chunks], [[i] * 3 for i in range(size)])
        assert chunks[0]["ingest_tokens_int"] == 7 + size * 3
    else:
        inserted.assert_not_called()
        assert encoder.calls == []
    assert copies == ([(size * 3, dtype)] if size > 2 else [])


@pytest.mark.parametrize("field,vector", [("q_2_vec", [1.0]), ("q_2_vec", [float("nan"), 1.0]), ("vector", [0.0, 1.0, 0.0]), ("text", ["invalid"]), ("text", None)])
async def test_invalid_text_or_conflicting_vectors_stop_before_index(monkeypatch: pytest.MonkeyPatch, db: Session, field: str, vector: list[float] | list[str] | None) -> None:
    from api.db.services.canvas_service import UserCanvasService
    from core.flow.pipeline import Pipeline

    chunks = [{"text": "valid", "q_2_vec": [0.0, 1.0]}, {"text": "invalid", field: vector}]
    monkeypatch.setattr(UserCanvasService, "get_by_id", lambda *a: SimpleNamespace(user_id="tenant", canvas_category="dataflow_canvas", dsl={}))
    binding = SimpleNamespace(pipeline_id="flow", default_flow="", digest="", parser_config={}, name="document")
    monkeypatch.setattr(db, "execute", Mock(return_value=Mock(one_or_none=lambda: binding)))
    monkeypatch.setattr(Pipeline, "__init__", lambda *a, **k: None)
    monkeypatch.setattr(Pipeline, "__str__", lambda *a: "pipeline")
    monkeypatch.setattr(Pipeline, "run", AsyncMock(return_value={"chunks": chunks}))
    progress: list[dict[str, Any]] = []
    monkeypatch.setattr(task_executor, "set_progress", lambda *a, **k: progress.append(k))
    monkeypatch.setattr(task_executor, "record_task_pipeline", lambda *a: None)
    monkeypatch.setattr(db, "get_bind", lambda: None)
    inserted = AsyncMock()
    monkeypatch.setattr(task_executor, "insert_chunks", inserted)
    await task_executor.run_dataflow(
        db, {"id": "task", "dataflow_id": "flow", "pipeline_id": "flow", "doc_id": "doc", "kb_id": "kb", "tenant_id": "tenant", "task_type": "dataflow", "name": "document"}
    )
    assert progress[-1]["prog"] == -1 and progress[-1]["msg"].startswith("Embedding failed")
    inserted.assert_not_called()


@pytest.mark.parametrize("payload", [{"json": [{"text": "2"}]}, {"output_format": "text", "text": "2"}, {"chunks": [{"text": "2"}]}])
async def test_embedding_only_accepts_parser_payload_without_a_filename(monkeypatch: pytest.MonkeyPatch, db: Session, payload: dict[str, Any]) -> None:
    encoder = Encoder("float32")
    monkeypatch.setattr(tokenizer_module, "db_connection", lambda: nullcontext(db))
    monkeypatch.setattr(tokenizer_module, "get_tenant_default_model_by_type", lambda *a: {})
    monkeypatch.setattr(tokenizer_module, "LLMBundle", lambda *a: encoder)
    tokenizer = tokenizer_module.Tokenizer.__new__(tokenizer_module.Tokenizer)
    tokenizer._param = tokenizer_module.TokenizerParam()
    tokenizer._param.search_method = ["embedding"]
    tokenizer._canvas = SimpleNamespace(_tenant_id="tenant", _kb_id=None)
    tokenizer.callback = lambda *a, **k: None
    await tokenizer._invoke(name=" ", **payload)
    assert encoder.calls == [["2"]]
    assert tokenizer.output("chunks") == [{"text": "2", "chunk_order_int": 0, "q_3_vec": [2.0] * 3}]
    assert tokenizer.output("embedding_token_consumption") == 3


async def test_tokenizer_ignores_stored_and_runtime_models_and_restores_dsl(monkeypatch: pytest.MonkeyPatch, db: Session) -> None:
    from core.flow import pipeline

    chosen = []
    monkeypatch.setattr(tokenizer_module.KnowledgebaseService, "get_by_id", lambda *_: SimpleNamespace(tenant_id="owner", tenant_embd_id=None, embd_id="dataset"))
    encoder = Encoder("float32", 3)
    monkeypatch.setattr(tokenizer_module, "db_connection", lambda: nullcontext(db))
    monkeypatch.setattr(tokenizer_module, "get_model_config_by_type_and_name", lambda session, owner, kind, ref: chosen.append((owner, kind, ref)) or {})
    monkeypatch.setattr(tokenizer_module, "LLMBundle", lambda *a: encoder)
    monkeypatch.setattr(pipeline, "has_canceled", lambda _: False)
    monkeypatch.setattr(pipeline.REDIS_CONN, "set_obj", lambda *a: None)
    node = {"obj": {"component_name": "Tokenizer", "params": {"setups": {"embedding_model": "saved"}, "search_method": ["embedding"]}}, "upstream": [], "downstream": []}
    runner = pipeline.Pipeline({"components": {"File": node, "Tokenizer:other": node}}, tenant_id="owner")
    runner._kb_id = "kb"
    runner.callback = lambda *a: None
    component = runner.get_component_obj("File")
    component.callback = lambda *a: None
    result = await runner.run(setups={"File": {"embedding_model": "override"}}, name="title", chunks=[{"text": "1"}], output_format="chunks")
    assert chosen == [("owner", "embedding", "dataset")]
    assert result["embedding_token_consumption"] == 6 and encoder.calls == [["title"], ["1"]]
    assert component._param.setups == runner.get_component_obj("Tokenizer:other")._param.setups == {"embedding_model": "saved"}


@pytest.mark.parametrize("binding", [None, SimpleNamespace(tenant_id="other", embd_id="external"), SimpleNamespace(tenant_id="owner", tenant_embd_id=None, embd_id=" ")])
async def test_stale_embedding_setup_never_rescues_inaccessible_or_unbound_dataset(monkeypatch: pytest.MonkeyPatch, db: Session, binding: Any) -> None:
    monkeypatch.setattr(tokenizer_module, "db_connection", lambda: nullcontext(db))
    monkeypatch.setattr(tokenizer_module.KnowledgebaseService, "get_by_id", lambda *_: binding)
    monkeypatch.setattr(tokenizer_module, "get_model_config_by_type_and_name", lambda *_: pytest.fail("unexpected model override"))
    monkeypatch.setattr(tokenizer_module, "get_tenant_default_model_by_type", lambda *_: pytest.fail("unexpected tenant fallback"))
    tokenizer = tokenizer_module.Tokenizer.__new__(tokenizer_module.Tokenizer)
    tokenizer._canvas = SimpleNamespace(_tenant_id="owner", _kb_id="kb")
    tokenizer._param = tokenizer_module.TokenizerParam()
    tokenizer._param.setups = {"embedding_model": "old"}
    with pytest.raises(ValueError, match="Dataset embedding model is unavailable"):
        await tokenizer._embedding("title", [{"text": "1"}])


@pytest.mark.parametrize(("limit", "budget"), [(-1, 8182), (0, 8182), (1, 1), (5, 5), (10, 10), (11, 1), (50, 40), (8192, 8182)])
async def test_classic_embedding_applies_model_limit_to_title_and_body(limit: int, budget: int) -> None:
    title = "Title " * 8300
    text = "body " * 8300
    mixed = "known 中文😄" * 2400
    docs = [{"docnm_kwd": title, "content_with_weight": source} for source in (text, mixed)]
    encoder = Encoder("float32")
    encoder.max_length = limit
    count = await task_executor.embedding(docs, encoder, {}, lambda **kwargs: None)
    assert count == 9
    assert len(encoder.calls) == 2
    for source, submitted in zip((title, text, mixed), [*encoder.calls[0], *encoder.calls[1]], strict=True):
        assert source.startswith(submitted)
        assert 0 < num_tokens_from_string(submitted) <= budget
        if source != mixed:
            assert num_tokens_from_string(submitted) == budget
    assert [row["content_with_weight"] for row in docs] == [text, mixed]
