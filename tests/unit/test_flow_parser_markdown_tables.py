"""Markdown goes through the production Flow dispatcher and downstream chunker."""

from typing import Any

import pytest
from PIL import Image

from agent.canvas import Graph
from core.app.naive import Markdown
from core.flow.chunker.token_chunker import TokenChunker, TokenChunkerParam
from core.flow.parser.parser import FileService, Parser, ParserParam

_TABLE = "| Name | Value |\n| --- | --- |\n| A | 1 |\n| B | 2 |"
_HTML = "<table>\n<thead>\n<tr>\n<th>Name</th>\n<th>Value</th>\n</tr>\n</thead>\n<tbody>\n<tr>\n<td>A</td>\n<td>1</td>\n</tr>\n<tr>\n<td>B</td>\n<td>2</td>\n</tr>\n</tbody>\n</table>"
_MD = f"Intro paragraph.\n\n{_TABLE}\n\nOutro paragraph.\n"


@pytest.fixture
def parser() -> Parser:
    graph = Graph('{"components": {}}')
    graph._doc_id = ""
    param = ParserParam()
    param.setups = {"markdown": param.setups["markdown"]}
    return Parser(graph, "Parser:initial", param)


@pytest.mark.parametrize("flatten", [False, True])
async def test_markdown_json_emits_one_table_between_its_neighbors(parser: Parser, monkeypatch: pytest.MonkeyPatch, flatten: bool) -> None:
    monkeypatch.setattr(FileService, "get_blob", lambda owner, file_id: _MD.encode())
    parser._param.setups["markdown"]["flatten_media_to_text"] = flatten
    output = await parser.invoke(name="sample.md", file={"created_by": "owner", "id": "file"})
    assert "_ERROR" not in output
    assert output["json"] == [
        {"doc_type_kwd": "text", "text": "Intro paragraph."},
        {"doc_type_kwd": "text" if flatten else "table", "text": _HTML},
        {"doc_type_kwd": "text", "text": "Outro paragraph."},
    ]
    if not flatten:
        param = TokenChunkerParam()
        param.table_context_size = 16
        chunker = TokenChunker(parser._canvas, "TokenChunker:initial", param)
        result = await chunker.invoke(**output)
        assert "_ERROR" not in result
        assert result["chunks"] == [output["json"][0], {"doc_type_kwd": "table", "text": "Intro paragraph." + _HTML + "Outro paragraph."}, output["json"][2]]


def test_markdown_text_keeps_table_html_between_paragraphs(parser: Parser) -> None:
    parser._param.setups["markdown"]["output_format"] = "text"
    parser._markdown("sample.md", _MD.encode())
    assert parser.output("text") == f"Intro paragraph.\n{_HTML}\nOutro paragraph."


@pytest.mark.parametrize("delimiter", [None, "`\n` `|`"])
def test_mixed_tables_preserve_occurrences_order_and_fences(parser: Parser, delimiter: str | None) -> None:
    parser._param.setups["markdown"]["delimiter"] = delimiter
    html = "<table><tr><td>first</td></tr></table>"
    fence = f"~~~markdown\n{_TABLE}\n~~~~"
    source = f"{html}\nFirst\nName | Value\n--- | ---\nA | 1\nB | 2\nSecond\n{fence}\n{_TABLE}\nThird\n{_TABLE}"
    parser._markdown("mixed.mdx", source.replace("\n", "\r\n").encode())
    chunks = parser.output("json")
    assert [item["doc_type_kwd"] for item in chunks] == ["table", "text", "table", "text", "text", "table", "text", "table"]
    assert [item["text"].replace("\r\n", "\n") for item in chunks] == [html, "First", _HTML, "Second", fence, _HTML, "Third", _HTML]


def test_markdown_table_images_stay_with_their_own_block(parser: Parser, monkeypatch: pytest.MonkeyPatch) -> None:
    images = {url: Image.new("RGB", (2, 2), color) for url, color in [("table.png", "red"), ("after.png", "blue")]}
    requested = []

    def load_images(self: Markdown, urls: list[str], cache: Any = None) -> tuple[list[Image.Image], Any]:
        requested.extend(urls)
        return [images[url] for url in urls], cache

    monkeypatch.setattr(Markdown, "load_images_from_urls", load_images)
    source = "Before\n| Name | Image |\n| --- | --- |\n| A | ![cell](table.png) |\nAfter ![end](after.png)\n~~~\n![literal](literal.png)\n~~~"
    parser._markdown("images.md", source.encode())
    chunks = parser.output("json")
    assert requested == ["table.png", "after.png"]
    assert [item["doc_type_kwd"] for item in chunks] == ["text", "table", "image", "text"]
    assert [item.get("image") for item in chunks] == [None, images["table.png"], images["after.png"], None]
    assert chunks[1]["text"].count('src="table.png"') == 1
    assert chunks[3]["text"] == "~~~\n![literal](literal.png)\n~~~"


def test_adjacent_and_irregular_tables_never_drop_cells(parser: Parser) -> None:
    wide = "Name | Value\n--- | ---\nA | 1 | last-cell"
    source = f"| Single |\n| --- |\n| Only |\n{_TABLE}\n\n{wide}"
    parser._markdown("edge.md", source.encode())
    chunks = parser.output("json")
    assert [chunk["doc_type_kwd"] for chunk in chunks] == ["table", "table", "table"]
    assert "<th>Single</th>" in chunks[0]["text"] and "<td>Only</td>" in chunks[0]["text"]
    assert chunks[1]["text"] == _HTML
    assert chunks[2]["text"] == wide
