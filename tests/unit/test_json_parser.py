"""Exercise the same public parser used for JSON uploads."""

import json

import pytest

from deepdoc.parser import JsonParser


@pytest.mark.parametrize("source", ["42", "0", "0.0", "false", "true", '"hello"', '"中文"', "18446744073709551631"])
def test_scalar_json_upload(source: str) -> None:
    parser = JsonParser()
    assert parser(source.encode()) == [source]
    assert parser.split_text(json.loads(source), ensure_ascii=False) == [source]


@pytest.mark.parametrize("source", ["null", '""', "{}", "[]"])
def test_empty_json_upload(source: str) -> None:
    assert JsonParser()(source.encode()) == []


def test_scalar_jsonl_keeps_record_boundaries_and_skips_empty_records() -> None:
    parser = JsonParser()
    lines = ['"one\u2028two"', "null", "[]", "false", "0", "{}", '{"a": null, "b": false}', '"尾部"', "not-json"]
    assert parser("\r\n".join(lines).encode()) == [lines[0], "false", "0", lines[6], lines[7]]
    assert parser(b"0\nfalse\n42") == ["0", "false", "42"]


def test_nested_data_survives_small_chunk_limits() -> None:
    parser = JsonParser(max_chunk_size=6, min_chunk_size=5)
    source = {"a": {"zero": 0, "b": False}, "b": None, "c": ""}
    chunks = parser.split_json(source)
    assert [next(iter(part)) for part in chunks] == ["a", "a", "b", "c"]
    assert [value for part in chunks for value in part.values()] == [{"zero": 0}, {"b": False}, None, ""]
    assert JsonParser()(b"[1, false, 0]") == ['{"0": 1, "1": false, "2": 0}']


def test_jsonl_uses_the_live_document_chunker() -> None:
    from core.app import naive

    result = naive.chunk("numbers.jsonl", binary=b"0\nfalse\nnull", lang="English", callback=lambda *args, **kwargs: None, parser_config={"chunk_token_num": 128})
    assert [chunk["content_with_weight"].split() for chunk in result] == [["0", "false"]]
