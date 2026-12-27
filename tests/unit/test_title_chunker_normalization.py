"""Format normalization through the real title chunker dispatch and strategies."""

from collections.abc import Iterator
from typing import Any

import pytest
from PIL import Image

from agent.canvas import Graph
from core.flow.chunker.title_chunker import TitleChunker, TitleChunkerParam
from core.flow.parser.pdf_chunk_metadata import PDF_POSITIONS_KEY


@pytest.fixture(params=["hierarchy", "group"])
def chunker(request: pytest.FixtureRequest) -> Iterator[TitleChunker]:
    graph = Graph('{"components": {}}', tenant_id="line-e-unit")
    graph._doc_id = None
    param = TitleChunkerParam()
    param.method = request.param
    param.hierarchy = 1
    param.levels = [[r"^\d+ "]]
    try:
        yield TitleChunker(graph, "title-normalization", param)
    finally:
        graph._thread_pool.shutdown(wait=True)


@pytest.mark.parametrize(
    ("output_format", "payload", "expected"),
    [
        ("text", "  Alpha  \n \t \n\tBeta\t\n\n", "Alpha\nBeta\n"),
        ("markdown", "    code()  \n \t \n\t- nested item  \n", "    code()  \n\t- nested item  \n"),
        ("html", "  <pre>\n\t  value  \n \t \n  </pre>  \n", "  <pre>\n\t  value  \n  </pre>  \n"),
    ],
)
async def test_text_formats_clean_blanks_and_preserve_formatting(chunker: TitleChunker, output_format: str, payload: str, expected: str) -> None:
    result = await chunker.invoke(name="source.txt", output_format=output_format, **{output_format: payload})

    assert "_ERROR" not in result
    assert result["output_format"] == "chunks"
    assert result["chunks"] == [{"text": expected}]


@pytest.mark.parametrize("output_format", ["text", "markdown", "html"])
@pytest.mark.parametrize("payload", [None, "", "  \t\n\u3000\n"])
async def test_blank_text_inputs_do_not_emit_chunks(chunker: TitleChunker, output_format: str, payload: str | None) -> None:
    result = await chunker.invoke(name="empty.txt", output_format=output_format, **{output_format: payload})

    assert "_ERROR" not in result
    assert result["chunks"] == []


@pytest.mark.parametrize("output_format", ["json", "chunks"])
@pytest.mark.parametrize("payload", [None, []])
async def test_empty_structured_inputs_do_not_fall_into_text_branch(chunker: TitleChunker, output_format: str, payload: list[dict[str, Any]] | None) -> None:
    result = await chunker.invoke(name="empty.pdf", output_format=output_format, **{output_format: payload})

    assert "_ERROR" not in result
    assert result["chunks"] == []


@pytest.mark.parametrize("output_format", ["json", "chunks"])
async def test_structured_outputs_keep_text_images_and_pdf_positions(chunker: TitleChunker, output_format: str) -> None:
    with Image.new("RGB", (2, 3), "red") as image:
        items = [
            {"text": "1 Intro @@1\t10\t20\t30\t40##", "doc_type_kwd": "text", PDF_POSITIONS_KEY: [[1, 10, 20, 30, 40]]},
            {"text": None, "doc_type_kwd": "image", "img_id": "tenant/image-1", "image": image, PDF_POSITIONS_KEY: [[2, 5, 15, 25, 35]]},
            {"text": "2 Next", "doc_type_kwd": "text", PDF_POSITIONS_KEY: [[3, 12, 22, 32, 42]]},
        ]
        result = await chunker.invoke(name="source.pdf", output_format=output_format, **{output_format: items})

        assert "_ERROR" not in result
        chunks = result["chunks"]
        assert len(chunks) == 3
        assert [item["doc_type_kwd"] for item in chunks] == ["text", "image", "text"]
        assert chunks[0]["text"] == "1 Intro \n"
        assert chunks[0]["position_int"] == [(1, 10, 20, 30, 40)]
        assert chunks[1]["text"] == ""
        assert chunks[1]["img_id"] == "tenant/image-1"
        assert chunks[1]["image"].size == image.size
        assert chunks[1]["image"].tobytes() == image.tobytes()
        assert chunks[1]["position_int"] == [(2, 5, 15, 25, 35)]
        assert chunks[2]["text"] == "2 Next\n"
        assert chunks[2]["position_int"] == [(3, 12, 22, 32, 42)]
        assert [chunk["page_num_int"] for chunk in chunks] == [[1], [2], [3]]
        assert all(PDF_POSITIONS_KEY not in chunk for chunk in chunks)
        assert items[1]["text"] is None  # normalization must not mutate upstream records
        chunks[1]["image"].close()


@pytest.mark.parametrize("output_format", ["json", "chunks"])
async def test_structured_root_heading_is_preserved(chunker: TitleChunker, output_format: str) -> None:
    chunker._param.root_chunk_as_heading = True
    root = "Document root " + "context " * 64
    body = "content " * 64
    items = [{"text": text, "doc_type_kwd": "text"} for text in [root, "1 First", body, "2 Second", body]]

    result = await chunker.invoke(name="source.pdf", output_format=output_format, **{output_format: items})

    assert "_ERROR" not in result
    chunks = result["chunks"]
    assert len(chunks) == 2
    assert chunks[0]["text"] == f"{root}\n\n1 First\n{body}\n"
    assert chunks[1]["text"] == f"{root}\n\n2 Second\n{body}\n"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"text": "  first ", "content": "old", "markdown": "stale"}, "first"),
        ({"content": "legacy", "html": "stale"}, "legacy"),
        ({"markdown": "    code()  ", "html": "stale"}, "    code()  "),
        ({"html": "  <li>item</li>"}, "  <li>item</li>"),
        ({"output_format": "html", "text": "stale", "html": "<b>new</b>"}, "<b>new</b>"),
        ({"output_format": "json", "json": [{"text": "item"}], "markdown": "stale"}, "item"),
        ({"json": [], "text": "stale"}, None),
        ({"chunks": [], "html": "stale"}, None),
        ({}, None),
    ],
)
async def test_untagged_title_inputs(chunker: TitleChunker, payload: dict[str, Any], expected: str | None) -> None:
    result = await chunker.invoke(name="note.md", **payload)
    assert "_ERROR" not in result and "content" not in result
    assert [item["text"].rstrip("\n") for item in result["chunks"]] == ([expected] if expected else [])


@pytest.mark.parametrize("output_format", ["json", "chunks"])
async def test_structured_heading_priority_and_unicode_boundaries(chunker: TitleChunker, output_format: str) -> None:
    from types import SimpleNamespace

    from core.flow.chunker.title_chunker.common import BODY_LEVEL
    from core.flow.chunker.title_chunker.group_chunker import GroupTitleChunker
    from core.flow.chunker.title_chunker.hierarchy_chunker import HierarchyTitleChunker

    chunker._param.levels = [["^Chapter", "^Sub"]]
    items = [
        {"text": "Chapter 1", "ck_type": "heading"},
        {"text": "Sub section", "ck_type": "heading"},
        {"text": "A reliable heading!", "ck_type": "heading"},
        {"text": "字 @@1", "ck_type": "heading", "layout_type": "title"},
        {"text": "345@position", "ck_type": "heading", "layout_type": "title"},
        {"text": "Useful heading", "layout_type": "section"},
        {"text": "Sub table", "doc_type_kwd": "table", "ck_type": "heading"},
        {"text": "Plain body"},
        {"text": "前文。 " + "汉" * 32 + " ：@@1"},
        {"text": "前文。" + "汉" * 31 + "："},
        {"text": "before!" + "x" * 32 + ":"},
        {"text": "before." + "x" * 32 + "；short:"},
        {"text": "汉" * 32 + "："},
        {"text": "前文？" + "汉" * 32},
    ]
    cls = GroupTitleChunker if chunker._param.method == "group" else HierarchyTitleChunker
    strategy = cls(chunker, SimpleNamespace(output_format=output_format, chunks=items, json_result=items))
    levels = strategy.resolve_frequency_levels(strategy.extract_line_records())["levels"]
    assert levels == [1, 2, 3, BODY_LEVEL, BODY_LEVEL, 3, BODY_LEVEL, BODY_LEVEL, 3, BODY_LEVEL, 3, BODY_LEVEL, BODY_LEVEL, BODY_LEVEL]

    # Low-information lines are still part of the body and must not be dropped.
    chunker._param.levels = [["^字", "^[0-9]+$"]]
    payload = [{"text": text, "ck_type": "heading"} for text in ["字", "345"]]
    result = await chunker.invoke(name="sample.docx", output_format=output_format, **{output_format: payload})
    assert [item["text"] for item in result["chunks"]] == ["字\n345\n"]


@pytest.mark.parametrize(
    ("titles", "expected"),
    [
        (["第一编 总则", "第二章 范围", "第一节 权利", "第九条 条款", "（一）内容"], [1, 2, 3, 4, 5]),
        (["1. Start", "2、Info", "12 30", "0.1 noise", "2... dots", "1.2.3的说明"], [3, 3, 0, 0, 0, 0]),
        (["一、简介", "（二）补充", "(1) 范围"], [3, 4, 5]),
        (["PART ONE", "Chapter IV", "Section 11", "Article 9"], [1, 2, 3, 4]),
        (["第一章 说明", "PART ONE"], [2, 0]),
        (["本文内容", "# Markdown"], [0, 0]),
        (["MATCH First", "第一章 内容"], [1, 0]),
    ],
)
def test_title_numbered_fallback(chunker: TitleChunker, titles: list[str], expected: list[int]) -> None:
    from types import SimpleNamespace

    from core.flow.chunker.title_chunker.common import BODY_LEVEL
    from core.flow.chunker.title_chunker.group_chunker import GroupTitleChunker
    from core.flow.chunker.title_chunker.hierarchy_chunker import HierarchyTitleChunker

    chunker._param.levels = [["^MATCH "]]
    cls = GroupTitleChunker if chunker._param.method == "group" else HierarchyTitleChunker
    items = [{"text": line} for line in titles] + [{"text": "Chapter I", "doc_type_kwd": "table"}, {"text": "Section 1", "doc_type_kwd": "image"}]
    strategy = cls(chunker, SimpleNamespace(output_format="json", json_result=items))
    levels = strategy.resolve_frequency_levels(strategy.extract_line_records())["levels"]
    assert levels == [level or BODY_LEVEL for level in expected] + [BODY_LEVEL, BODY_LEVEL]


async def test_numbered_titles_preserve_paragraphs_when_rules_miss(chunker: TitleChunker) -> None:
    chunker._param.levels = [["^MATCH "]]
    # Each section must exceed the grouping strategy's 32-token lower bound.
    first, second = "第一章 范围\n" + "内容甲" * 30, "第二章 义务\n" + "内容乙" * 30
    out = await chunker.invoke(name="terms.txt", output_format="text", text=f"{first}\n{second}")
    assert "_ERROR" not in out
    assert [row["text"].strip() for row in out["chunks"]] == [first, second]
