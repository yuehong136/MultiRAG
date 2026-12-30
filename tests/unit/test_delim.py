"""Canonical delimiters and the active consumers that interpret them."""

import pytest

from core.nlp import naive_merge, naive_merge_docx, naive_merge_with_images
from core.nlp.delim import compile_delimiter_pattern, parse_delimiter_field


@pytest.mark.parametrize(
    ("value", "text", "expected"),
    [
        ("A`END`", "aAendENDmore", ["aA", "end", "more"]),
        ("`.*`", "a.*b...c", ["a", "b...c"]),
        ("|`||`", "x||y|z", ["x", "y|", "z"]),
        ("`🧪``🧪🧪`", "甲🧪🧪乙🧪丙", ["甲", "乙", "丙"]),
        (["END", "E", "END"], "ENDoneENDENDtwoE", ["ENDoneENDEND", "twoE"]),
        (["`ab", "cd`"], "x`abZcd`y", ["x`ab", "Zcd`", "y"]),
        (["`ABC`", "`abc`"], "ABCaaaAbcabcbbb", ["aaaAbc", "bbb"]),
        ("\r\n|`END`", "a\nb\nENDc\nd\n", ["a\n", "b\n", "c\n", "d\n"]),
        (["\t", "`END`"], "a\tENDb\t", ["a\t", "b\t"]),
        (".\r\n", "..a...\n\nb.", ["..a...\n\n", "b."]),
        ("|", "||||||", []),
        (r"`\n`", "one\\ntwo\nthree", ["one", "two\nthree"]),
    ],
)
def test_delimiters_are_literal_and_longest_first(value: str | list[str], text: str, expected: list[str]) -> None:
    pattern = compile_delimiter_pattern(value)
    assert pattern
    assert [text[start:end] for start, end in pattern.spans(text)] == expected


def test_crlf_duplicates_and_incomplete_grouping() -> None:
    assert compile_delimiter_pattern("") is None
    assert parse_delimiter_field("a\r\n\ra`ab`a`xx") == ["a", "\n", "`ab`", "`", "x"]
    assert parse_delimiter_field("``") == ["`"]
    pattern = compile_delimiter_pattern(["x", "🧪", "abc", "`.*`", "01"])
    assert pattern and pattern.regex.pattern == r"abc|\.\*|01|x|🧪"


def test_records_ignore_token_limit_and_keep_images() -> None:
    raw = "x.end.*AacENDz"
    expected = ["x.end", "Aac", "z"]
    image = object()
    assert naive_merge(raw, 1, "`END``.*`") == expected
    assert naive_merge_with_images([(raw, "")], [image], 1, "`END``.*`") == (expected, [image] * 3)


def test_docx_flushes_wrapped_records_before_media() -> None:
    image = object()
    chunks, image_indexes = naive_merge_docx([("a", None, ""), ("b#", None, ""), ("", image, ""), ("c", None, ""), ("", None, "<table/>"), ("d#e", None, "")], chunk_token_num=1, delimiter="`#`")
    assert [item["text"] for item in chunks] == ["a\nb", "", "c", "<table/>", "d", "e"]
    assert image_indexes == [1] and chunks[1]["image"] is image
