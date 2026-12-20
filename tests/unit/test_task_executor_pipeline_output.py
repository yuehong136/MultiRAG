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
