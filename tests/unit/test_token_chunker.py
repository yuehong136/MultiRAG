"""Structured payload selection across real ingestion component calls."""

from collections.abc import Iterator

import pytest

from agent.canvas import Graph
from common.token_utils import num_tokens_from_string
from core.flow.chunker.title_chunker import TitleChunker, TitleChunkerParam
from core.flow.chunker.token_chunker import TokenChunker, TokenChunkerParam


@pytest.fixture
def graph() -> Iterator[Graph]:
    graph = Graph('{"components": {}}', tenant_id="owner")
    graph._doc_id = None
    try:
        yield graph
    finally:
        graph._thread_pool.shutdown(wait=True)


@pytest.mark.parametrize("mode", ["one", "delimiter", "token_size", "length"])
@pytest.mark.parametrize(
    ("output_format", "chunks", "expected"),
    [
        ("chunks", [{"text": "CHAPTER-AWARE"}], ["CHAPTER-AWARE"]),
        ("chunks", [], []),
        ("chunks", None, []),
        ("json", [{"text": "CHAPTER-AWARE"}], ["RAW-PARSER-JSON"]),
        (None, [{"text": "CHAPTER-AWARE"}], ["RAW-PARSER-JSON"]),
    ],
)
async def test_token_chunker_selects_declared_input(graph: Graph, mode: str, output_format: str | None, chunks: list[dict[str, str]] | None, expected: list[str]) -> None:
    settings = TokenChunkerParam()
    settings.delimiter_mode = mode
    node = TokenChunker(graph, "token", settings)
    out = await node.invoke(name="doc.md", output_format=output_format, chunks=chunks, json=[{"text": "RAW-PARSER-JSON"}])
    assert "_ERROR" not in out
    assert out["output_format"] == "chunks"
    assert [row["text"] for row in out["chunks"]] == expected


async def test_title_to_token_keeps_chapter_output_when_raw_json_is_forwarded(graph: Graph) -> None:
    title = TitleChunkerParam()
    title.hierarchy = 1
    title.levels = [[r"^# "]]
    chapters = await TitleChunker(graph, "title", title).invoke(name="doc.md", output_format="markdown", markdown="# One\nBody A\n# Two\nBody B", json=[{"text": "RAW-PARSER-JSON"}])
    assert chapters["output_format"] == "chunks"
    assert len(chapters["chunks"]) == 2
    assert chapters["json"] == [{"text": "RAW-PARSER-JSON"}]
    token = TokenChunkerParam()
    token.delimiter_mode = "one"
    token.delimiters = ["`Body`"]
    out = await TokenChunker(graph, "token", token).invoke(**chapters)
    assert "_ERROR" not in out
    assert out["chunks"] == [{"text": "\n".join(chapter["text"] for chapter in chapters["chunks"])}]


@pytest.mark.parametrize(
    ("delimiters", "children", "want"),
    [
        (["|"], [], ["a|", "b||", "c"]),
        (["`|``||`", "."], [], ["a", "b", "c"]),
        (["."], ["|", "||"], ["a|", "b||", "c"]),
        (["."], ["`|`", "`||`"], ["a", "b", "c"]),
    ],
)
async def test_token_custom_boundaries(graph: Graph, delimiters: list[str], children: list[str], want: list[str]) -> None:
    settings = TokenChunkerParam()
    settings.delimiter_mode = "delimiter"
    settings.delimiters = delimiters
    settings.children_delimiters = children
    output = await TokenChunker(graph, "token", settings).invoke(name="doc.md", output_format="markdown", markdown="a|b||c")
    assert "_ERROR" not in output
    assert [row["text"] for row in output["chunks"]] == want
    if children:
        assert all(row["mom"] == "a|b||c" for row in output["chunks"])


async def test_token_delimiter_respects_non_text(graph: Graph) -> None:
    settings = TokenChunkerParam()
    settings.delimiters = ["`|`"]
    rows = [{"text": "|||"}, {"text": "a|b"}, {"doc_type_kwd": "table", "text": "<td>a|b</td>"}]
    out = await TokenChunker(graph, "token", settings).invoke(name="note.pdf", output_format="json", json=rows)
    assert "_ERROR" not in out
    assert [(row["text"], row["doc_type_kwd"]) for row in out["chunks"]] == [("a", "text"), ("b", "text"), ("<td>a|b</td>", "table")]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("alpha section\n666\nbeta section", ["alpha section", "beta section"]),
        ("666甲666666乙666", ["甲", "乙"]),
        ("unchanged", ["unchanged"]),
    ],
)
async def test_custom_delimiter_removes_wrapped_boundaries(graph: Graph, text: str, expected: list[str]) -> None:
    settings = TokenChunkerParam()
    settings.delimiter_mode = "delimiter"
    settings.delimiters = ["`666`"]
    result = await TokenChunker(graph, "token", settings).invoke(name="doc.txt", output_format="text", text=text)
    assert "_ERROR" not in result
    assert [row["text"] for row in result["chunks"]] == expected


def test_overlap_does_not_copy_pdf_tags_or_lose_source() -> None:
    from core.flow.chunker.token_chunker import _merge_text_chunks

    original = [
        {"ck_type": "text", "text": "test " * 60 + "x@@1\t1\t2\t3\t4##", "tk_nums": 190, "_pdf_positions": [[1, 1, 2, 3, 4]]},
        {"ck_type": "text", "text": "y", "tk_nums": 10, "_pdf_positions": [[2, 1, 2, 3, 4]]},
    ]
    result = _merge_text_chunks(original, 62, 50)
    assert len(result) == 2 and result[1]["text"].endswith("x\ny")
    assert "@@" not in "".join(item["text"] for item in result)
    assert result[1]["_pdf_positions"] == [[1, 1, 2, 3, 4], [2, 1, 2, 3, 4]]
    assert all(item["tk_nums"] == num_tokens_from_string(item["text"]) <= 62 for item in result)
    assert original[1]["text"] == "y"
    merged = _merge_text_chunks(original, 1024, 0)
    assert merged[0]["_pdf_positions"] == [[1, 1, 2, 3, 4], [2, 1, 2, 3, 4]]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0, 0),
        (0.2, 20),
        ("20", 20),
        (0.29, 29),
        (0.57, 57),
        (33.5, 34),
        ("0.93", 90),
        (0.125, 13),
        (0.285, 28),
        (1, 1),
        (0.95, 90),
        (95, 90),
        (-20, 0),
        (1e300, 90),
        (None, 0),
        ("", 0),
        ("wrong", 0),
        (True, 0),
        (float("inf"), 0),
        (float("nan"), 0),
    ],
)
def test_token_overlap_normalization(raw: object, expected: int) -> None:
    from common.float_utils import normalize_overlapped_percent

    assert normalize_overlapped_percent(raw) == expected
    settings = TokenChunkerParam()
    settings.update({"overlapped_percent": raw})
    settings.check()
    settings.update({"chunk_token_size": 32})
    assert settings.overlapped_percent == expected and settings.chunk_token_size == 32


@pytest.mark.parametrize("raw", [-1, 95, float("inf"), float("nan"), True])
def test_token_direct_overlap_is_strict(raw: float) -> None:
    settings = TokenChunkerParam()
    settings.overlapped_percent = raw
    with pytest.raises(ValueError):
        settings.check()


@pytest.mark.parametrize(("raw", "percent"), [(0.2, 20), (20, 20), ("20", 20), (0.29, 29), ("0.29", 29), (0.57, 57), (0.93, 90), (90, 90)])
async def test_token_overlap_applies_to_text_and_structured_rows(graph: Graph, raw: int | float | str, percent: int) -> None:
    settings = TokenChunkerParam()
    settings.delimiter_mode = "token_size"
    settings.chunk_token_size = 8
    settings.delimiters = []
    settings.update({"overlapped_percent": raw})
    settings.check()
    first, second = "甲📚" * 30, "乙🧪" * 22
    node = TokenChunker(graph, "text", settings)
    text = await node.invoke(name="sample.txt", output_format="text", text=first + "\r\n\r\n" + second)
    assert "_ERROR" not in text

    assert settings.overlapped_percent == percent
    assert len(text["chunks"]) > 2
    assert all(0 < num_tokens_from_string(row["text"]) <= 8 for row in text["chunks"])
    assert text["chunks"][0]["text"].startswith(first[0])
    assert text["chunks"][-1]["text"].endswith(second[-1])
    assert len("".join(row["text"] for row in text["chunks"])) > len(first + second) + 2
    data = [{"text": first}, {"text": second}, {"text": "table", "doc_type_kwd": "table"}, {"text": "after"}, {"text": "image", "doc_type_kwd": "image", "img_id": "source"}, {"text": "last"}]
    parsed = await TokenChunker(graph, "json", settings).invoke(name="sample.pdf", output_format="json", json=data)
    assert "_ERROR" not in parsed
    assert [row["text"] for row in parsed["chunks"][-4:]] == ["table", "after", "image", "last"]
    assert parsed["chunks"][-2]["img_id"] == "source"
    assert all(0 < num_tokens_from_string(row["text"]) <= 8 for row in parsed["chunks"])
    assert len("".join(row["text"] for row in parsed["chunks"][:-4])) > len(first + second)
    assert data[0]["text"] == first and data[1]["text"] == second


async def test_token_budget_normalizes_blank_lines_and_keeps_punctuation(graph: Graph) -> None:
    settings = TokenChunkerParam()
    settings.update({"delimiter_mode": "token_size", "delimiters": [], "chunk_token_size": 128, "overlapped_percent": 30})
    settings.update({"chunk_token_size": 128})
    assert settings.overlapped_percent == 30
    settings.update({"overlapped_percent": 0})
    assert settings.overlapped_percent == 0
    tag = "@@7\t1\t8\t2\t9##"
    for sep in ("\n", "\r", "\r\n"):
        result = await TokenChunker(graph, "text", settings).invoke(name="sample.txt", output_format="text", text=f"one{tag}{sep * 3}two{sep}three")
        assert [row["text"] for row in result["chunks"]] == ["one\n\n\ntwo\nthree"]
    settings.chunk_token_size = 8
    long = "U.S. and U.K. 中文" * 200 + "tail"
    result = await TokenChunker(graph, "text", settings).invoke(name="sample.txt", output_format="text", text=long)
    assert "".join(row["text"] for row in result["chunks"]) == long
    assert all(num_tokens_from_string(row["text"]) <= 8 for row in result["chunks"])
    text = "A!?乙；丙！丁。" * 80 + "end"
    result = await TokenChunker(graph, "text", settings).invoke(name="sample.txt", output_format="text", text=text)
    assert len(result["chunks"]) > 2
    assert "".join(row["text"] for row in result["chunks"]) == text
    source = [{"text": "alpha" + tag, "positions": [[7, 1, 8, 2, 9]]}, {"text": tag}]
    result = await TokenChunker(graph, "json", settings).invoke(name="incoming.txt", output_format="json", json=source)
    assert [row["text"] for row in result["chunks"]] == ["alpha"]
    assert result["chunks"][0]["page_num_int"] == [7]
    assert source[0]["text"] == "alpha" + tag


@pytest.mark.parametrize("fmt", ["text", "markdown", "json", "chunks"])
async def test_token_lossless_long_unicode_input(graph: Graph, fmt: str) -> None:
    settings = TokenChunkerParam()
    settings.update({"chunk_token_size": 17, "delimiter_mode": "token_size", "delimiters": ["。", "!", "；"]})
    sample = ("alpha. beta!中。🧪新闻；" * 400) + "tail"
    payload = sample if fmt in {"text", "markdown"} else [{"text": sample}]
    out = await TokenChunker(graph, "unicode", settings).invoke(name="source", output_format=fmt, **{fmt: payload})
    assert "_ERROR" not in out
    assert len(out["chunks"]) > 100
    assert all(0 < num_tokens_from_string(row["text"]) <= 17 for row in out["chunks"])
    assert "".join(row["text"] for row in out["chunks"]) == sample


async def test_token_chapters_and_child_position_slices(graph: Graph) -> None:
    settings = TokenChunkerParam()
    settings.update({"chunk_token_size": 128, "overlapped_percent": 20, "children_delimiters": ["`||`"]})
    source = [{"text": "甲甲||乙乙", "positions": [[i, 1, 3, 4, 5] for i in range(1, 5)]}, {"text": "second chapter"}]
    out = await TokenChunker(graph, "chapters", settings).invoke(name="source.txt", output_format="chunks", chunks=source)
    assert "_ERROR" not in out
    rows = out["chunks"]
    assert [item["text"] for item in rows] == ["甲甲", "乙乙", "second chapter"]
    assert [item["mom"] for item in rows] == [source[0]["text"], source[0]["text"], source[1]["text"]]
    assert all(item["tk_nums"] == num_tokens_from_string(item["text"]) for item in rows)
    assert rows[0]["page_num_int"] == [1, 2] and rows[1]["page_num_int"] == [3, 4]
    assert len(source[0]["positions"]) == 4


@pytest.mark.parametrize("fmt", ["text", "markdown", "json", "chunks"])
@pytest.mark.parametrize(
    ("separator", "delimiters", "intact"),
    [("\r\n", None, True), ("\n", ["\n"], True), ("END", ["END"], True), ("END", ["OTHER"], False), ("。", [], True), ("。", None, False)],
)
async def test_token_budget_prefers_configured_boundaries(graph: Graph, fmt: str, separator: str, delimiters: list[str] | None, intact: bool) -> None:
    sentences = [f"Sentence {i:02d} alpha beta gamma delta epsilon zeta eta theta iota kappa{' detail' * (i % 5)}." for i in range(30)]
    text = separator.join(sentences)
    settings = TokenChunkerParam()
    settings.chunk_token_size = 128
    if delimiters is not None:
        settings.delimiters = delimiters
    settings.check()
    assert num_tokens_from_string(text) > 128
    payload = text if fmt in {"text", "markdown"} else [{"text": text}]
    result = await TokenChunker(graph, "soft", settings).invoke(name="source.txt", output_format=fmt, **{fmt: payload})
    assert "_ERROR" not in result
    bodies = [row["text"] for row in result["chunks"]]
    assert 1 < len(bodies) < len(sentences)
    assert "".join(bodies) == text.replace("\r\n", "\n")
    assert all(0 < num_tokens_from_string(body) <= 128 for body in bodies)
    assert all(sum(sentence in body for body in bodies) == 1 for sentence in sentences) is intact


@pytest.mark.parametrize(
    ("fragments", "separators", "expected"),
    [
        (["oneE", "N", "Dtwo", "threeEND", "ENDfour"], ["`END`"], ["one", "two\nthree", "four"]),
        (["one", "two", "three"], ["`\n`"], ["one", "two", "three"]),
        (["one@@", "two", "three"], ["@@"], ["one@@", "\ntwo\nthree"]),
        (["one\r\n", "two", "three"], ["\n"], ["one\n", "two\n", "three"]),
        (["one", "two", "three"], ["`one\ntwo`"], ["three"]),
        (["a中", "🚀b", "c"], ["`中🚀`", "`中`"], ["a", "b\nc"]),
    ],
)
async def test_records_cross_source_edges(graph: Graph, fragments: list[str], separators: list[str], expected: list[str]) -> None:
    param = TokenChunkerParam()
    param.update({"delimiter_mode": "delimiter", "delimiters": separators, "chunk_token_size": 1, "overlapped_percent": 50})
    result = await TokenChunker(graph, "token", param).invoke(name="sample.txt", output_format="json", json=[{"text": text} for text in fragments])
    assert "_ERROR" not in result
    assert [doc["text"] for doc in result["chunks"]] == expected


@pytest.mark.parametrize("mode", ["delimiter", "token_size"])
async def test_record_spans_stop_at_media_and_explicit_chapters(graph: Graph, mode: str) -> None:
    param = TokenChunkerParam()
    param.update({"delimiter_mode": mode, "delimiters": ["`##`"]})
    rows = [
        {"text": "head", "positions": [[2, 1, 4, 1, 4]]},
        {"text": "left#", "positions": [[3, 1, 4, 1, 4]]},
        {"text": "#right", "positions": [[4, 1, 4, 1, 4]]},
        {"doc_type_kwd": "table", "text": "a##b"},
        {"text": "tail#"},
        {"text": "#image", "img_id": "preview"},
        {"text": "last"},
    ]
    result = await TokenChunker(graph, "token", param).invoke(name="sample.pdf", output_format="json", json=rows)
    assert "_ERROR" not in result
    docs = result["chunks"]
    assert [doc["text"] for doc in docs] == ["head\nleft", "right", "a##b", "tail#", "#image", "last"]
    assert docs[0]["page_num_int"] == [2, 3]
    assert docs[1]["page_num_int"] == [4]
    assert docs[4]["img_id"] == "preview"
    assert rows[1]["text"] == "left#"
    chapter = await TokenChunker(graph, "chapter", param).invoke(name="sample.txt", output_format="chunks", chunks=rows[:3])
    assert [doc["text"] for doc in chapter["chunks"]] == ["head", "left#", "#right"]


@pytest.mark.parametrize("fmt", ["text", "json"])
async def test_pipeline_text_parser_defers_delimiter_removal(graph: Graph, fmt: str) -> None:
    from core.flow.parser.parser import Parser, ParserParam

    config = ParserParam()
    config.setups["text&code"].update({"output_format": fmt, "delimiter": "`END`", "chunk_token_num": 4})
    parser = Parser(graph, "read", config)
    body = "ENDfirstENDENDsecond\r\nENDlastEND"
    parser._code("data.txt", body.encode())
    source = config.outputs[fmt]["value"]
    restored = "".join(row["text"] for row in source) if fmt == "json" else source
    assert restored == body.replace("\r\n", "\n")
    param = TokenChunkerParam()
    param.update({"delimiter_mode": "delimiter", "delimiters": ["`END`"]})
    result = await TokenChunker(graph, "token", param).invoke(name="data.txt", output_format=fmt, **{fmt: source})
    assert [doc["text"] for doc in result["chunks"]] == ["first", "second", "last"]


@pytest.mark.parametrize(("mode", "expected"), [("one", ["Alpha\n\nBeta"]), ("token_size", ["Alpha\n\nBeta"]), ("delimiter", ["Alpha\n\n", "Beta"])])
async def test_parser_newlines_are_not_inserted_twice(graph: Graph, mode: str, expected: list[str]) -> None:
    param = TokenChunkerParam()
    param.update({"delimiter_mode": mode, "delimiters": ["\n"]})
    result = await TokenChunker(graph, "token", param).invoke(name="doc.txt", output_format="json", json=[{"text": "Alpha\n\n"}, {"text": "Beta"}])
    assert [row["text"] for row in result["chunks"]] == expected
