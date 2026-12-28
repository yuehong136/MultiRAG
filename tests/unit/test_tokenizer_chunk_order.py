import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from common.token_utils import num_tokens_from_string
from core.flow.parser.pdf_chunk_metadata import PDF_POSITIONS_KEY
from core.flow.tokenizer import tokenizer as tokenizer_module
from core.flow.tokenizer.tokenizer import Tokenizer, TokenizerParam


def _make_tokenizer():
    param = TokenizerParam()
    param.search_method = ["full_text"]
    tokenizer = Tokenizer.__new__(Tokenizer)
    tokenizer._param = param
    tokenizer._canvas = SimpleNamespace(_kb_id=None, _tenant_id="tenant-1")
    tokenizer.callback = lambda *args, **kwargs: None
    tokenizer._id = "tokenizer-1"
    return tokenizer


def _outputs(tokenizer):
    return {key: value["value"] for key, value in tokenizer._param.outputs.items()}


def test_tokenizer_writes_chunk_order_and_finalizes_pdf_fields():
    tokenizer = _make_tokenizer()

    asyncio.run(
        tokenizer._invoke(
            name="sample.pdf",
            chunks=[
                {"text": "first", PDF_POSITIONS_KEY: [[0, 1, 2, 3, 4]]},
                {"text": "second"},
            ],
        )
    )

    chunks = _outputs(tokenizer)["chunks"]

    assert [chunk["chunk_order_int"] for chunk in chunks] == [0, 1]
    assert chunks[0]["position_int"] == [(1, 1, 2, 3, 4)]
    assert chunks[0]["page_num_int"] == [1]
    assert chunks[0]["top_int"] == [3]
    assert PDF_POSITIONS_KEY not in chunks[0]


def test_tokenizer_accepts_empty_chunk_outputs():
    tokenizer = _make_tokenizer()

    asyncio.run(tokenizer._invoke(name="empty.pdf", output_format="chunks", chunks=[]))

    assert _outputs(tokenizer)["chunks"] == []


def test_tokenizer_accepts_empty_json_outputs():
    tokenizer = _make_tokenizer()

    asyncio.run(tokenizer._invoke(name="empty.json", output_format="json", json=[]))

    assert _outputs(tokenizer)["chunks"] == []


def test_tokenizer_embedding_skips_blank_text_chunks(monkeypatch):
    calls = []

    class DummyDb:
        def __enter__(self):
            return object()

        def __exit__(self, exc_type, exc, tb):
            return False

    class DummyEmbeddingBundle:
        max_length = 128

        def __init__(self, *args, **kwargs):
            pass

        def encode(self, texts):
            calls.append(list(texts))
            return np.array([[float(index + 1), float(len(text))] for index, text in enumerate(texts)]), len(texts)

    monkeypatch.setattr(tokenizer_module, "db_connection", lambda: DummyDb())
    monkeypatch.setattr(tokenizer_module, "get_tenant_default_model_by_type", lambda *args, **kwargs: {})
    monkeypatch.setattr(tokenizer_module, "LLMBundle", DummyEmbeddingBundle)

    tokenizer = _make_tokenizer()
    tokenizer._param.search_method = ["embedding"]
    chunks = [
        {"text": "   "},
        {"text": "<table></table>"},
        {"text": " alpha "},
    ]

    result, token_count = asyncio.run(tokenizer._embedding("sample.pdf", chunks))

    assert result is chunks
    assert token_count == 2
    assert calls == [["sample.pdf"], ["alpha"]]
    assert not any(key.startswith("q_") for key in chunks[0])
    assert not any(key.startswith("q_") for key in chunks[1])
    assert "q_2_vec" in chunks[2]


def _bind_encoder(monkeypatch: pytest.MonkeyPatch, limit: int) -> list[list[str]]:
    calls: list[list[str]] = []

    class Encoder:
        max_length = limit

        def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
            calls.append(texts)
            return np.array([[1.0, 2.0]] * len(texts)), len(texts)

    monkeypatch.setattr(tokenizer_module, "db_connection", lambda: nullcontext(object()))
    monkeypatch.setattr(tokenizer_module, "get_tenant_default_model_by_type", lambda *args: {})
    monkeypatch.setattr(tokenizer_module, "LLMBundle", lambda *args: Encoder())
    return calls


@pytest.mark.parametrize("methods", [["full_text"], ["embedding"], ["full_text", "embedding"]])
@pytest.mark.parametrize("fmt", ["chunks", "json"])
def test_filter_then_resequence_all_index_methods(monkeypatch: pytest.MonkeyPatch, methods: list[str], fmt: str) -> None:
    calls = _bind_encoder(monkeypatch, 64)
    tokenizer = _make_tokenizer()
    tokenizer._param.search_method = methods
    rows: list[dict[str, Any]] = [
        {},
        {"text": " ", "summary": " "},
        {"content_with_weight": "first", "chunk_order_int": 15},
        {"image": "photo"},
        {"summary": "summary"},
        {"img_id": "stored"},
        {"text": "last", "summary": "  ", "chunk_order_int": 0},
    ]
    asyncio.run(tokenizer._invoke(name="sample.txt", output_format=fmt, **{fmt: rows}))
    output = _outputs(tokenizer)["chunks"]
    assert [item["chunk_order_int"] for item in output] == list(range(5))
    assert output[0]["text"] == "first" and output[1]["image"] == "photo"
    assert output[2]["summary"] == "summary" and output[3]["img_id"] == "stored" and output[4]["text"] == "last"
    if "embedding" in methods:
        assert calls == [["sample.txt"], ["first", "last"]]
        assert _outputs(tokenizer)["embedding_token_consumption"] == 3
    else:
        assert not calls


@pytest.mark.parametrize(("limit", "budget"), [(-10, 8182), (0, 8182), (1, 1), (2, 2), (10, 10), (11, 1), (24, 14)])
def test_embedding_title_and_content_respect_small_models(monkeypatch: pytest.MonkeyPatch, limit: int, budget: int) -> None:
    calls = _bind_encoder(monkeypatch, limit)
    text = "known " * 8300
    tokenizer = _make_tokenizer()
    tokenizer._param.search_method = ["embedding"]
    _, count = asyncio.run(tokenizer._embedding(text, [{"text": text}]))
    assert count == 2
    assert len(calls) == 2
    for batch in calls:
        assert len(batch) == 1
        assert num_tokens_from_string(batch[0]) == budget and text.startswith(batch[0])


def test_batch_bounds_and_empty_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _bind_encoder(monkeypatch, 64)
    monkeypatch.setattr(tokenizer_module.settings, "EMBEDDING_BATCH_SIZE", 2)
    tokenizer = _make_tokenizer()
    tokenizer._param.search_method = ["embedding"]
    asyncio.run(tokenizer._invoke(name="doc", chunks=[{}, {"summary": " "}, {"text": ""}]))
    assert _outputs(tokenizer)["chunks"] == []
    assert not calls
    asyncio.run(tokenizer._invoke(name="", chunks=[{"text": c} for c in "abcde"]))
    assert calls == [["a", "b"], ["c", "d"], ["e"]]
    assert _outputs(tokenizer)["embedding_token_consumption"] == 5


def test_embedding_title_and_content_preserve_unicode_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _bind_encoder(monkeypatch, 2)
    tokenizer = _make_tokenizer()
    tokenizer._param.search_method = ["embedding"]
    text = "a😄中文" * 50
    _, count = asyncio.run(tokenizer._embedding(text, [{"text": text}]))
    assert count == 2
    assert calls == [["a"], ["a"]]


def test_embedding_rejects_unrepresentable_text_before_call(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _bind_encoder(monkeypatch, 1)
    tokenizer = _make_tokenizer()
    tokenizer._param.search_method = ["embedding"]
    with pytest.raises(ValueError, match="first character"):
        asyncio.run(tokenizer._embedding("", [{"text": "😄"}]))
    assert not calls
