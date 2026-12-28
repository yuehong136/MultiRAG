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
    assert "TagChunker" not in loaded
    # A saved user canvas may still contain the retired template's chunker.
    saved = json.loads((templates / "ingestion_pipeline_qa.json").read_text().replace("QAChunker", "TagChunker"))
    custom = Pipeline(saved["dsl"], tenant_id="owner")
    assert "TagChunker" in {node["obj"].component_name for node in custom.components.values()}
    assert {"OneChunker", "QAChunker", "TableChunker", "PresentationChunker", "TitleChunker", "TokenChunker"} <= loaded


@pytest.mark.parametrize(
    ("kind", "fmt", "source", "expected"),
    [
        ("One", "json", [{"text": "one"}, {"text": "two", "image": "img"}], [{"text": "one\ntwo", "doc_type_kwd": "text", "ck_type": "text", "image": "img"}]),
        ("Table", "json", [{"text": "row1"}, {"text": "row2"}], [{"text": "row1"}, {"text": "row2"}]),
        ("Presentation", "json", [{"text": "slide", "image": "img"}], [{"text": "slide", "image": "img"}]),
        ("QA", "markdown", "# Parent\n## Child\nAnswer: detail", [{"content_with_weight": "Question: Parent\nChild\tAnswer: <p>detail</p>"}]),
        ("QA", "html", "<table><tr><td>Question: one?</td><td>A: two</td></tr></table>", [{"content_with_weight": "Question: one?\tAnswer: two"}]),
        ("QA", "text", "Q: ask\tA: answer\nmore", [{"content_with_weight": "Question: ask\tAnswer: answer\nmore"}]),
        ("Tag", "text", "prefix\nbody\tone.two, three", [{"content_with_weight": "prefix\nbody", "tag_kwd": ["one_two", "three"]}]),
    ],
)
async def test_builtin_chunkers_feed_tokenizer(kind: str, fmt: str, source: Any, expected: list[dict[str, Any]]) -> None:
    graph = Pipeline({"components": {}}, tenant_id="owner", language="English")
    graph.callback = lambda *args, **kwargs: None
    name = kind + "Chunker"
    param = component_class(name + "Param")()
    if kind == "QA":
        param.lang = "English"
    node = component_class(name)(graph, name, param)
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


@pytest.mark.parametrize("weight", [-0.01, 1.1, float("nan"), float("inf")])
def test_tokenizer_rejects_bad_filename_weight(weight: float) -> None:
    params = component_class("TokenizerParam")()
    params.filename_embd_weight = weight
    with pytest.raises(ValueError, match="Filename weight"):
        params.check()


@pytest.mark.parametrize("bad_call", [0, 1, 2])
async def test_tokenizer_truncates_title_and_rejects_negative_usage(monkeypatch: pytest.MonkeyPatch, bad_call: int) -> None:
    from contextlib import nullcontext

    import numpy as np

    from core.flow.tokenizer import tokenizer

    calls: list[list[str]] = []

    class Encoder:
        max_length = 11

        def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
            calls.append(texts)
            return np.ones((len(texts), 3)), -1 if len(calls) == bad_call else 2

    graph = Pipeline({"components": {}}, tenant_id="owner")
    params = tokenizer.TokenizerParam()
    params.search_method = ["embedding"]
    node = tokenizer.Tokenizer(graph, "Tokenizer", params)
    monkeypatch.setattr(tokenizer, "db_connection", nullcontext)
    monkeypatch.setattr(tokenizer, "get_tenant_default_model_by_type", lambda *args: {})
    monkeypatch.setattr(tokenizer, "LLMBundle", lambda *args: Encoder())
    chunks: list[dict[str, Any]] = [{"text": "world again"}]
    if bad_call:
        with pytest.raises(ValueError, match="token consumption"):
            await node._embedding("hello there", chunks)
        assert "q_3_vec" not in chunks[0] and len(calls) == bad_call
    else:
        result, tokens = await node._embedding("hello there", chunks)
        assert calls == [["hello"], ["world"]]
        assert result[0]["q_3_vec"] == [1.0] * 3 and tokens == 4


async def test_full_text_tokenizer_normalizes_index_arrays() -> None:
    graph = Pipeline({"components": {}}, tenant_id="owner")
    graph.callback = lambda *args, **kwargs: None
    params = component_class("TokenizerParam")()
    params.search_method = ["full_text"]
    row = {"text": "Test body", "questions": " Q1, Q2?\r\n \nQ3?\n", "keywords": 'first，second、third | second; "fourth"'}
    result = await component_class("Tokenizer")(graph, "Tokenizer", params).invoke(name="doc", output_format="chunks", chunks=[row])
    assert not result.get("_ERROR"), result
    chunk = result["chunks"][0]
    assert chunk["question_kwd"] == ["Q1, Q2?", "Q3?"]
    assert chunk["important_kwd"] == ["first", "second", "third", "fourth"]
    assert chunk["question_tks"] and chunk["important_tks"]


@pytest.mark.parametrize(
    ("lang", "fmt", "content", "expected"),
    [
        ("English", "text", "A language model\tQ How does it work", "Question: A language model\tAnswer: Q How does it work"),
        ("ENGLISH", "text", "QUESTION: Hello\tANSWER：world", "Question: Hello\tAnswer: world"),
        ("Chinese", "text", "问题：谁？\t回答：我", "问题：谁？\t回答：我"),
        ("English", "markdown", "#Parent\n###Child\nANSWER: **text**", "Question: Parent\nChild\tAnswer: <p><strong>text</strong></p>"),
    ],
)
async def test_qa_chunker_content(lang: str, fmt: str, content: str, expected: str) -> None:
    graph = Pipeline({"components": {}}, tenant_id="owner", language="English")
    params = component_class("QAChunkerParam")()
    params.update({"lang": lang})
    qa = component_class("QAChunker")(graph, "QAChunker", params)
    result = await qa.invoke(name="doc", output_format=fmt, **{fmt: content})
    assert not result.get("_ERROR")
    assert [item["content_with_weight"] for item in result["chunks"]] == [expected]


def test_qa_markdown_respects_fences_and_heading_depth() -> None:
    from core.app.qa import rmPrefix
    from core.flow.chunker.builtin import _markdown_pairs

    assert rmPrefix("Assistant\tResponse") == "Response"
    text = "#One\n```\n#Not a heading\n```\n#######Not a heading\n##Two\nnext"
    assert list(_markdown_pairs(text)) == [(0, "One", text.split("\n", 1)[1].split("\n##Two")[0]), (5, "One\nTwo", "next")]


def test_pipeline_templates_keep_editor_and_executable_edges_in_sync() -> None:
    templates = Path(__file__).parents[2] / "agent/templates"
    files = sorted(templates.glob("ingestion_pipeline_*.json"))
    assert len(files) == 13
    assert not (templates / "ingestion_pipeline_tag.json").exists()
    files.extend(templates / f"{key}.json" for key in ("advanced_ingestion_pipeline", "chunk_summary", "title_chunker"))
    auto = "Extractor:AutoExtractDefault"
    seen_ids = set()
    for path in files:
        raw = json.loads(path.read_text())
        assert raw["id"] not in seen_ids
        seen_ids.add(raw["id"])
        graph = raw["dsl"]["graph"]
        nodes = raw["dsl"]["components"]
        assert {n["id"] for n in graph["nodes"]} == set(nodes)
        assert {(e["source"], e["target"]) for e in graph["edges"]} == {(key, target) for key, node in nodes.items() for target in node["downstream"]}
        parser = next(n["obj"]["params"] for n in nodes.values() if n["obj"]["component_name"] == "Parser")
        assert "setups" not in parser and set(parser) - {"outputs"}
        if path.stem.startswith("ingestion_pipeline_"):
            name = path.stem.removeprefix("ingestion_pipeline_")
            assert (auto in nodes) == (name not in {"qa", "resume", "table"})
        if auto in nodes:
            params = nodes[auto]["obj"]["params"]
            assert params["field_name"] == params["llm_id"] == ""
            assert params["auto_keywords"] == params["auto_questions"] == params["auto_tags"] == 0
            (before,) = nodes[auto]["upstream"]
            (after,) = nodes[auto]["downstream"]
            assert nodes[before]["downstream"] == [auto] and nodes[after]["upstream"] == [auto]
            assert nodes[after]["obj"]["component_name"] == "Tokenizer"
        if path.stem == "ingestion_pipeline_resume":
            params = nodes["Extractor:ThreeDrinksAct"]["obj"]["params"]
            assert params["field_name"] and params["auto_keywords"] == params["auto_questions"] == params["auto_tags"] == 0
        for node in graph["nodes"]:
            if node["id"].startswith("Extractor:"):
                form = node["data"]["form"]
                executable = nodes[node["id"]]["obj"]["params"]
                if path.stem.startswith("ingestion_pipeline_"):
                    assert form["auto_tags"] == executable["auto_tags"] == 0
                    assert form["enable_metadata"] == executable["enable_metadata"] == 0
                    assert form["metadata"] == executable["metadata"] == []
                else:
                    # Older saved custom graphs omit the new, disabled option.
                    assert "auto_tags" not in form and "auto_tags" not in executable
        runtime = Pipeline(raw["dsl"], tenant_id="owner")
        assert set(runtime.components) == set(nodes)


@pytest.mark.parametrize("fmt", ["html", "text"])
async def test_qa_pipeline_quoted_records(monkeypatch: pytest.MonkeyPatch, fmt: str) -> None:
    from core.flow.parser import parser as flow

    text = 'first,one\n"second,\nquestion","two\t""words""\ncontinued"\nthird,three'
    graph = Pipeline({"components": {}}, tenant_id="owner", language="English")
    monkeypatch.setattr(graph, "callback", lambda *args, **kwargs: None)
    payload = {"name": "questions.csv", "output_format": fmt, "text": text}
    if fmt == "html":
        monkeypatch.setattr(flow.FileService, "get_blob", lambda *_: text.encode())
        param = flow.ParserParam().update({"spreadsheet": {"output_format": "html", "suffix": ["csv"]}})
        param.check()
        payload = await flow.Parser(graph, "Parser:sheet", param).invoke(name="questions.csv", file={"created_by": "owner", "id": "input"})
        assert not payload.get("_ERROR"), payload.get("_ERROR")
        assert payload["output_format"] == "html"
    param = component_class("QAChunkerParam")()
    param.lang = "English"
    qa = component_class("QAChunker")(graph, "QAChunker", param)
    result = await qa.invoke(**payload)
    assert not result.get("_ERROR"), result.get("_ERROR")
    assert [row["content_with_weight"] for row in result["chunks"]] == [
        "Question: first\tAnswer: one",
        'Question: second,\nquestion\tAnswer: two\t"words"\ncontinued',
        "Question: third\tAnswer: three",
    ]


@pytest.mark.parametrize("extension", ["csv", "txt"])
async def test_tag_quoted_record_spans_and_prefix(extension: str) -> None:
    from core.app import tag

    source = '\ufeffprefix\r\n"RAG,\r\n""guide""","RAG,ops.example"\r\ncontinuation\r\nsecond,tag'
    expected = [('prefix\nRAG,\n"guide"', ["RAG", "ops_example"]), ("continuation\nsecond", ["tag"])]
    graph = Pipeline({"components": {}}, tenant_id="owner", language="English")
    graph.callback = lambda *args, **kwargs: None
    node = component_class("TagChunker")(graph, "TagChunker", component_class("TagChunkerParam")())
    filename = f"tags.{extension}"
    output = await node.invoke(name=filename, output_format="text", text=source)
    assert not output.get("_ERROR"), output
    rows = tag.chunk(filename, source.encode(), callback=graph.callback)
    assert [(row["content_with_weight"], row["tag_kwd"]) for row in output["chunks"]] == expected
    assert [(row["content_with_weight"], row["tag_kwd"]) for row in rows] == expected
    assert [row["top_int"] for row in rows] == [[1], [4]]
    assert [row["top_int"] for row in output["chunks"]] == [[1], [4]]


def test_qa_tab_literal_quotes_do_not_hide_later_records() -> None:
    from core.flow.chunker.builtin import _pairs

    text = 'first\t"literal\nsecond\tcorrect'
    assert list(_pairs(text, tags=False)) == [(0, "first", '"literal'), (1, "second", "correct")]
    assert list(_pairs(text, tags=True)) == [(0, "first", '"literal'), (1, "second", "correct")]


@pytest.mark.parametrize(
    ("fmt", "source", "indices"),
    [
        ("text", '\n"Q:: multi,\nquestion",A:: answer\nnext,more', [1, 3]),
        ("markdown", "\n# Parent\n## Topic\nANSWER: details", [2]),
        ("html", "<table><tr><td></td></tr><tr><td>Question: title</td><td>A: answer</td></tr></table>", [1]),
        ("json", [{"text": "Q: title\tA: answer", "image": "img", "positions": [[2, 1, 2, 3, 4]], "_pdf_positions": [[2, 1, 2, 3, 4]]}], [0]),
    ],
)
async def test_qa_source_and_default_language(fmt: str, source: Any, indices: list[int]) -> None:
    graph = Pipeline({"components": {}}, tenant_id="owner", language="English")
    qa = component_class("QAChunker")(graph, "QAChunker", component_class("QAChunkerParam")())
    result = await qa.invoke(name="doc", output_format=fmt, **{fmt: source})
    assert not result.get("_ERROR"), result
    rows = result["chunks"]
    assert [row["top_int"] for row in rows] == [[index] for index in indices]
    assert all(row["content_with_weight"].startswith("问题：") for row in rows)
    if fmt == "text":
        assert rows[0]["content_with_weight"] == "问题：multi,\nquestion\t回答：answer"
    if fmt == "json":
        assert rows[0]["image"] == "img"
        assert rows[0]["positions"] == rows[0]["_pdf_positions"] == [[2, 1, 2, 3, 4]]


@pytest.mark.parametrize("fmt", ["json", "chunks"])
async def test_one_chunker_retains_geometry_only_for_one_source(fmt: str) -> None:
    graph = Pipeline({"components": {}}, tenant_id="owner", language="English")
    source = {"text": "slide", "image": "img", "doc_type_kwd": "image", "positions": [[2, 10, 22, 30, 44]], "_pdf_positions": [[1, 10, 22, 30, 44]]}
    for items in [[source], [source, {"text": "notes", "positions": [[4, 1, 2, 3, 4]]}]]:
        node = component_class("OneChunker")(graph, "OneChunker", component_class("OneChunkerParam")())
        result = await node.invoke(name="slides", output_format=fmt, **{fmt: items})
        assert not result.get("_ERROR"), result
        (row,) = result["chunks"]
        assert row["image"] == "img"
        if len(items) == 1:
            assert row["text"] == "slide"
            assert row["positions"] == source["positions"]
            assert row["_pdf_positions"] == source["_pdf_positions"]
        else:
            assert row["text"] == "slide\nnotes"
            assert "positions" not in row and "_pdf_positions" not in row


@pytest.mark.parametrize(
    ("fmt", "source", "indices"),
    [
        ("text", "\nstart\nsecond\nthird\ttag\n\nnext\ta.b", [1, 5]),
        ("markdown", '\ufeff\n"first\nitem",tag\n\n"raw\r\nline",extra,column\nnext,a.b', [1, 6]),
        ("html", "<table><tr><td>bad</td></tr><tr><td>abc</td><td>a.b</td></tr></table>", [1]),
        ("json", [{"text": "\n\nabc\ta.b"}], [2]),
    ],
)
async def test_tag_chunker_uses_physical_row_starts(fmt: str, source: Any, indices: list[int]) -> None:
    graph = Pipeline({"components": {}}, tenant_id="owner", language="English")
    node = component_class("TagChunker")(graph, "TagChunker", component_class("TagChunkerParam")())
    result = await node.invoke(name="doc", output_format=fmt, **{fmt: source})
    assert not result.get("_ERROR"), result
    rows = result["chunks"]
    assert [row["top_int"] for row in rows] == [[i] for i in indices]
    assert rows[-1]["tag_kwd"] == ["a_b"]
    if fmt == "markdown":
        assert rows[0]["content_with_weight"] == "first\nitem"
        assert rows[1]["content_with_weight"] == '"raw\nline",extra,column\nnext'
    elif fmt == "text":
        assert rows[0]["content_with_weight"] == "start\nsecond\nthird"


@pytest.mark.parametrize("extension", ["csv", "txt"])
async def test_tag_tab_delimited_quoted_fields(extension: str) -> None:
    from core.app import tag
    from core.flow.extractor.extractor_tag import parse_examples

    source = '\ufeff\r\n"a\tb,\r\n""quoted"""\t"news,ops.example"\r\nprefix\r\nsecond\tplain,tag\r\n'
    expected = [('a\tb,\n"quoted"', ["news", "ops_example"]), ("prefix\nsecond", ["plain", "tag"])]
    graph = Pipeline({"components": {}}, tenant_id="owner", language="English")
    graph.callback = lambda *args, **kwargs: None
    node = component_class("TagChunker")(graph, "TagChunker", component_class("TagChunkerParam")())
    name = f"labels.{extension}"
    output = await node.invoke(name=name, output_format="text", text=source)
    assert not output.get("_ERROR"), output
    rows = tag.chunk(name, source.encode(), callback=graph.callback)
    for parsed in (rows, output["chunks"]):
        assert [(row["content_with_weight"], row["tag_kwd"]) for row in parsed] == expected
    assert [row["top_int"] for row in rows] == [[1], [4]]
    assert [row["top_int"] for row in output["chunks"]] == [[1], [3]]
    assert parse_examples(source.encode(), name) == [(content, tuple(tags)) for content, tags in expected]
    assert parse_examples(b'"comma\tcontent",one\nsecond,two', name) == [("comma\tcontent", ("one",)), ("second", ("two",))]
    assert parse_examples(b"first, part\nsecond, part\nlast\tone,two", name) == [("first, part\nsecond, part\nlast", ("one", "two"))]
    assert parse_examples(b'literal "\talpha\nnext\tbeta', name) == [('literal "', ("alpha",)), ("next", ("beta",))]
