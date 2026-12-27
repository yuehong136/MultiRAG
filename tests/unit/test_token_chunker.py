"""Structured payload selection across real ingestion component calls."""

from collections.abc import Iterator

import pytest

from agent.canvas import Graph
from core.flow.chunker.title_chunker import TitleChunker, TitleChunkerParam
from core.flow.chunker.token_chunker import TokenChunker, TokenChunkerParam


@pytest.fixture
def graph() -> Iterator[Graph]:
    graph = Graph('{"components": {}}', tenant_id="owner")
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
        (["|"], [], ["a|b||c"]),
        (["`|``||`", "."], [], ["a|", "b||", "c"]),
        # naive_merge prefixes the merged paragraph with a newline. The
        # child split preserves both the first segment and its parent verbatim.
        (["."], ["|", "||"], ["\na|", "b||", "c"]),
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
        assert all(row["mom"] == "\na|b||c" for row in output["chunks"])


async def test_token_delimiter_respects_non_text(graph: Graph) -> None:
    settings = TokenChunkerParam()
    settings.delimiters = ["`|`"]
    rows = [{"text": "|||"}, {"text": "a|b"}, {"doc_type_kwd": "table", "text": "<td>a|b</td>"}]
    out = await TokenChunker(graph, "token", settings).invoke(name="note.pdf", output_format="json", json=rows)
    assert "_ERROR" not in out
    assert [(row["text"], row["doc_type_kwd"]) for row in out["chunks"]] == [("a|", "text"), ("b", "text"), ("<td>a|b</td>", "table")]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("alpha section\n666\nbeta section", ["alpha section\n666", "\nbeta section"]),
        ("666甲666666乙666", ["甲666", "乙666"]),
        ("unchanged", ["unchanged"]),
    ],
)
async def test_custom_delimiter_stays_with_previous_text(graph: Graph, text: str, expected: list[str]) -> None:
    settings = TokenChunkerParam()
    settings.delimiter_mode = "delimiter"
    settings.delimiters = ["`666`"]
    result = await TokenChunker(graph, "token", settings).invoke(name="doc.txt", output_format="text", text=text)
    assert "_ERROR" not in result
    assert [row["text"] for row in result["chunks"]] == expected


def test_overlap_does_not_copy_pdf_tags_or_lose_source() -> None:
    from core.flow.chunker.token_chunker import _merge_text_chunks_by_token_size

    original = [
        {"ck_type": "text", "text": "x@@1\t1\t2\t3\t4##", "tk_nums": 190, "_pdf_positions": [[1, 1, 2, 3, 4]]},
        {"ck_type": "text", "text": "y", "tk_nums": 10, "_pdf_positions": [[2, 1, 2, 3, 4]]},
    ]
    result = _merge_text_chunks_by_token_size(original, 64, 50)
    assert result[1]["text"] == "xy"
    assert original[1]["text"] == "y"
    merged = _merge_text_chunks_by_token_size(original, 1024, 0)
    assert merged[0]["_pdf_positions"] == [[1, 1, 2, 3, 4], [2, 1, 2, 3, 4]]
