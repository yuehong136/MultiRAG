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
