"""DOCX sections through the ingestion parser and the normal image writer."""

from io import BytesIO
from typing import Any

import pytest
from docx import Document
from PIL import Image

from agent.canvas import Graph
from core.flow.parser.parser import FileService, Parser, ParserParam


async def parse_docx(monkeypatch: pytest.MonkeyPatch, data: bytes, **setup: Any) -> tuple[dict[str, Any], dict[str, bytes]]:
    stored: dict[str, bytes] = {}

    def save(*, bucket: str, fnm: str, binary: bytes) -> None:
        stored[f"{bucket}-{fnm}"] = binary

    monkeypatch.setattr(FileService, "get_blob", lambda owner, file_id: data)
    monkeypatch.setattr("core.flow.parser.parser.task_image_writer", lambda canvas: save)
    monkeypatch.setattr("core.flow.parser.parser.enhance_media_sections_with_vision", lambda *_a, **_kw: None)
    graph = Graph('{"components": {}}')
    graph._doc_id = ""
    param = ParserParam().update({"docx": setup})
    param.check()
    parser = Parser(graph, "Parser:initial", param)
    result = await parser.invoke(name="sample.DOCX", file={"created_by": "owner", "id": "doc"})
    assert "_ERROR" not in result
    return result, stored


@pytest.mark.parametrize("flatten", [True, False])
async def test_sections_keep_title_media_and_table(monkeypatch: pytest.MonkeyPatch, flatten: bool) -> None:
    doc = Document()
    doc.add_heading("Weather", level=1)
    doc.add_paragraph("Before")
    stream = BytesIO()
    Image.new("RGB", (7, 9), "green").save(stream, "PNG")
    doc.add_picture(stream)
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "A&B"
    doc.add_paragraph("After")
    stream = BytesIO()
    doc.save(stream)
    result, stored = await parse_docx(monkeypatch, stream.getvalue(), output_format="json", flatten_media_to_text=flatten)
    assert result["output_format"] == "json"
    title, start, figure, table, end = result["json"]
    assert (title["ck_type"], title["layout_type"], title["text"]) == ("heading", "title", "Weather")
    assert start["text"] == "Before" and "ck_type" not in start and end["text"] == "After"
    assert figure["layout_type"] == "figure" and figure["doc_type_kwd"] == ("text" if flatten else "image")
    assert "image" not in figure and set(stored) == {figure["img_id"]}
    with Image.open(BytesIO(stored[figure["img_id"]])) as img:
        assert img.size == (7, 9)
    assert table["doc_type_kwd"] == ("text" if flatten else "table") and "<td>A&amp;B</td>" in table["text"]
    assert result["file"]["id"] == "doc" and "outlines" in result["file"]


async def test_blank_and_explicit_markdown(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = Document()
    stream = BytesIO()
    doc.save(stream)
    result, stored = await parse_docx(monkeypatch, stream.getvalue(), output_format="json")
    assert result["json"] == [{"text": "", "doc_type_kwd": "text"}] and stored == {}
    doc.add_heading("Report", level=2)
    doc.add_paragraph("End")
    stream = BytesIO()
    doc.save(stream)
    result, _ = await parse_docx(monkeypatch, stream.getvalue(), output_format="markdown")
    assert result["output_format"] == "markdown"
    assert "Report" in result["markdown"] and "End" in result["markdown"]
    assert not result.get("json")
