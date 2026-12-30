"""HTTP parser defaults are interpreted as literal characters by the text splitter."""

from __future__ import annotations

import pytest

from api.utils.api_utils import get_parser_config
from api.utils.validation_utils import ParentChildConfig, ParserConfig
from core.nlp.delim import compile_delimiter_pattern, parse_delimiter_field


@pytest.mark.parametrize(
    "delimiter",
    [
        pytest.param(ParserConfig().delimiter, id="parser"),
        pytest.param(ParentChildConfig().children_delimiter, id="children"),
        pytest.param(get_parser_config("knowledge_graph", None)["delimiter"], id="graph"),
        pytest.param(get_parser_config("knowledge_graph", {})["delimiter"], id="graph-empty"),
        pytest.param(get_parser_config("naive", {"parent_child": {"use_parent_child": True}})["children_delimiter"], id="enabled-children"),
    ],
)
def test_default_delimiter_preserves_word_and_backslash(delimiter: str) -> None:
    assert delimiter == "\n"
    assert parse_delimiter_field(delimiter) == ["\n"]
    pattern = compile_delimiter_pattern(delimiter)
    assert pattern is not None
    text = "information\\notes\nnext"
    assert [text[i:j] for i, j in pattern.spans(text)] == ["information\\notes\n", "next"]


@pytest.mark.parametrize("delimiter", [r"\n", "\r\n", ".;"])
def test_explicit_delimiter_is_not_reinterpreted(delimiter: str) -> None:
    assert ParserConfig(delimiter=delimiter).delimiter == delimiter
    assert ParentChildConfig(children_delimiter=delimiter).children_delimiter == delimiter
    assert get_parser_config("knowledge_graph", {"delimiter": delimiter})["delimiter"] == delimiter
    assert get_parser_config("naive", None)["children_delimiter"] == ""
