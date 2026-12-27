from core.svr.task_executor import _normalize_pipeline_output_chunks


def test_normalize_pipeline_output_chunks_treats_empty_payloads_as_zero_chunks():
    for output in [
        {"embedding_token_consumption": 7, "chunks": []},
        {"embedding_token_consumption": 7, "json": []},
        {"embedding_token_consumption": 7, "markdown": ""},
        {"embedding_token_consumption": 7, "text": ""},
        {"embedding_token_consumption": 7, "html": ""},
        {"embedding_token_consumption": 7},
    ]:
        chunks, token_count = _normalize_pipeline_output_chunks(output)

        assert chunks == []
        assert token_count == 7


def test_normalize_pipeline_output_chunks_uses_field_presence_and_deepcopies():
    output = {
        "embedding_token_consumption": 3,
        "chunks": [{"text": "alpha"}],
        "json": [{"text": "fallback"}],
    }

    chunks, token_count = _normalize_pipeline_output_chunks(output)
    chunks[0]["text"] = "changed"

    assert token_count == 3
    assert chunks == [{"text": "changed"}]
    assert output["chunks"] == [{"text": "alpha"}]


def test_normalize_pipeline_output_chunks_keeps_scalar_text_outputs_as_strings() -> None:
    assert _normalize_pipeline_output_chunks({"text": "alpha"}) == ([{"text": "alpha"}], 0)
    assert _normalize_pipeline_output_chunks({"markdown": "alpha"}) == ([{"text": "alpha"}], 0)
    assert _normalize_pipeline_output_chunks({"html": "alpha"}) == ([{"text": "alpha"}], 0)


def test_normalize_pipeline_output_chunks_keeps_the_indexed_toc_payload() -> None:
    payload = '[{"title": "目录", "ids": ["chunk-1"]}]'
    toc = {"toc": payload, "content_with_weight": payload, "toc_kwd": "toc", "available_int": 0}
    ordinary = {"text": "Ordinary content", "toc": "A user-defined field"}

    chunks, _ = _normalize_pipeline_output_chunks({"chunks": [ordinary, toc]})

    assert chunks == [ordinary, {"content_with_weight": payload, "toc_kwd": "toc", "available_int": 0}]
    assert toc["toc"] == payload


def test_index_terms_preserve_explicit_embedding_only_selection() -> None:
    from core.flow.tokenizer.tokenizer import finalize_index_terms

    chunk = {"questions": " Q1, Q2?\r\n\nQ3?  ", "keywords": "one，two;three | one", "summary": "summary"}
    finalize_index_terms(chunk, tokenizer_ran=True, language="English")
    assert chunk == {"question_kwd": ["Q1, Q2?", "Q3?"], "important_kwd": ["one", "two", "three"]}


def test_index_terms_preserve_tokenizer_arrays_and_tokens() -> None:
    from core.flow.tokenizer.tokenizer import finalize_index_terms

    stored = {"question_kwd": ["selected"], "question_tks": "Q", "important_kwd": ["keyword"], "important_tks": "K", "content_ltks": "L", "content_sm_ltks": "S"}
    for ran in (True, False):
        chunk = dict(stored, questions="original", keywords="original", summary="original")
        finalize_index_terms(chunk, tokenizer_ran=ran, language=None)
        assert chunk == stored


def test_embedding_token_count_represents_a_valid_document_ledger() -> None:
    import pytest

    from common.token_utils import embedding_token_count

    assert embedding_token_count(7.0, 1) == 8
    assert embedding_token_count(0) == 0
    for count in (-1, True, 1.1, float("inf"), float("nan"), "1", None, 2**31 - 1):
        with pytest.raises(ValueError, match="token consumption"):
            embedding_token_count(count, 1)


def test_nullable_text_aliases_preserve_weighted_body_and_structured_fields() -> None:
    ordinary = {"text": "raw", "content_with_weight": "explicit"}
    chunks = [{"text": None, "content_with_weight": "indexed"}, {"text": "raw", "content_with_weight": None, "chunk_data": {"score": 0}}, ordinary]
    rows, _ = _normalize_pipeline_output_chunks({"chunks": chunks})
    assert rows == [{"content_with_weight": "indexed"}, {"text": "raw", "chunk_data": {"score": 0}}, ordinary]
    assert "text" in chunks[0] and "content_with_weight" in chunks[1]
    # Invalid chunks must still reach the worker's validation, not turn into a successful empty document.
    assert _normalize_pipeline_output_chunks({"chunks": [{"text": None}]}) == ([{}], 0)
