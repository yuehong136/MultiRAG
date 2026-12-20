import json
from pathlib import Path
from typing import Any

import pytest

from agent.component import component_class
from core.flow.pipeline import Pipeline


def test_builtin_graphs_load_all_registered_nodes() -> None:
    templates = Path(__file__).parents[2] / "agent/templates"
    loaded: set[str] = set()
    for template in templates.glob("ingestion_pipeline_*.json"):
        raw = json.loads(template.read_text())
        graph = Pipeline(raw["dsl"], tenant_id="owner")
        loaded.update(node["obj"].component_name for node in graph.components.values())
    assert {"OneChunker", "TagChunker", "QAChunker", "TableChunker", "PresentationChunker", "TitleChunker", "TokenChunker"} <= loaded


@pytest.mark.parametrize(
    ("kind", "fmt", "source", "expected"),
    [
        ("One", "json", [{"text": "one"}, {"text": "two", "image": "img"}], [{"text": "one\ntwo", "doc_type_kwd": "text", "ck_type": "text", "image": "img"}]),
        ("Table", "json", [{"text": "row1"}, {"text": "row2"}], [{"text": "row1"}, {"text": "row2"}]),
        ("Presentation", "json", [{"text": "slide", "image": "img"}], [{"text": "slide", "image": "img"}]),
        ("QA", "markdown", "# Parent\n## Child\nAnswer: detail", [{"content_with_weight": "Question: Parent\nChild\tAnswer: detail"}]),
        ("QA", "html", "<table><tr><td>Question: one?</td><td>A: two</td></tr></table>", [{"content_with_weight": "Question: one?\tAnswer: two"}]),
        ("QA", "text", "Q: ask\tA: answer\nmore", [{"content_with_weight": "Question: ask\tAnswer: answer\nmore"}]),
        ("Tag", "text", "prefix\nbody\tone.two, three", [{"content_with_weight": "prefix\nbody", "tag_kwd": ["one_two", "three"]}]),
    ],
)
async def test_builtin_chunkers_feed_tokenizer(kind: str, fmt: str, source: Any, expected: list[dict[str, Any]]) -> None:
    graph = Pipeline({"components": {}}, tenant_id="owner", language="English")
    graph.callback = lambda *args, **kwargs: None
    name = kind + "Chunker"
    node = component_class(name)(graph, name, component_class(name + "Param")())
    value = await node.invoke(name="doc", output_format=fmt, **{fmt: source})
    assert not value.get("_ERROR"), value.get("_ERROR")
    for row, match in zip(value["chunks"], expected, strict=True):
        assert match.items() <= row.items()
    params = component_class("TokenizerParam")()
    params.search_method = ["full_text"]
    result = await component_class("Tokenizer")(graph, "Tokenizer", params).invoke(**value)
    assert not result.get("_ERROR"), result.get("_ERROR")
    assert len(result["chunks"]) == len(expected)
    for row in result["chunks"]:
        assert row["text"] and row["content_ltks"]
        if kind == "QA":
            assert row["text"] == row["content_with_weight"]
            assert "detail" not in row["content_ltks"]


@pytest.mark.parametrize(("source", "expected"), [("audio", "speech2text"), ("video", "image2text")])
def test_parser_template_uses_tenant_default(monkeypatch: pytest.MonkeyPatch, source: str, expected: str) -> None:
    from contextlib import nullcontext

    from core.flow.parser import parser

    graph = Pipeline({"components": {}}, tenant_id="owner", language="English")
    graph.callback = lambda *args, **kwargs: None
    param = parser.ParserParam()
    param.setups = {source: {"output_format": "text"}}
    node = parser.Parser(graph, "Parser", param)

    class Bundle:
        def __init__(self, db: object, tenant: str, config: tuple[str, str]) -> None:
            assert tenant == "owner" and config == ("owner", expected)

        def transcription(self, path: str) -> str:
            assert Path(path).read_bytes() == b"audio"
            return "transcript"

        async def async_chat(self, **kwargs: Any) -> str:
            assert kwargs["video_bytes"] == b"video"
            return "transcript"

    monkeypatch.setattr(parser, "db_connection", nullcontext)
    monkeypatch.setattr(parser, "get_tenant_default_model_by_type", lambda db, tenant, kind: (tenant, kind))
    monkeypatch.setattr(parser, "LLMBundle", Bundle)
    getattr(node, "_" + source)("example.mp4", source.encode())
    assert node.output("text") == "transcript"


def test_legacy_empty_tokenizer_settings_only() -> None:
    params = component_class("TokenizerParam")()
    params.setups = []
    params.check()
    assert params.setups == {}
    params.setups = ["foreign"]
    with pytest.raises(ValueError, match="embedding model identifier"):
        params.check()
