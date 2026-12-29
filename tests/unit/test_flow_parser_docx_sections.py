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


async def test_numbered_list_and_text_box_preserve_reading_order(monkeypatch: pytest.MonkeyPatch) -> None:
    from docx.oxml import parse_xml

    doc = Document()
    doc.add_paragraph("Before")
    for value in ["First", "Second", "Third"]:
        doc.add_paragraph(value, style="List Number").add_run(" item")
    paragraph = doc.add_paragraph("Before box")
    paragraph.add_run()._r.append(
        parse_xml("""
        <mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"
          xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
          <mc:Choice Requires="wps"><w:drawing><w:txbxContent>
            <w:p><w:r><w:t>Line </w:t></w:r><w:r><w:t>1</w:t></w:r></w:p>
            <w:p/><w:p><w:r><w:t>Line 2</w:t></w:r></w:p>
          </w:txbxContent></w:drawing></mc:Choice>
          <mc:Fallback><w:pict><w:txbxContent><w:p><w:r><w:t>Duplicate</w:t></w:r></w:p></w:txbxContent></w:pict></mc:Fallback>
        </mc:AlternateContent>""")
    )
    paragraph.add_run("After box")
    doc.add_paragraph("End")
    stream = BytesIO()
    doc.save(stream)
    result, stored = await parse_docx(monkeypatch, stream.getvalue(), output_format="json")
    assert [item["text"] for item in result["json"]] == ["Before", "First item", "Second item", "Third item", "Before box", "Line 1\nLine 2", "After box", "End"]
    assert stored == {}


@pytest.mark.parametrize("fmt", ["json", "markdown"])
@pytest.mark.parametrize("enabled", [False, True])
async def test_docx_toc_keeps_matching_body_heading_and_following_table(monkeypatch: pytest.MonkeyPatch, fmt: str, enabled: bool) -> None:
    doc = Document()
    doc.add_heading("Table of Contents", level=1)
    doc.add_paragraph("Chapter One .... 1")
    doc.add_paragraph("Chapter Two .... 2")
    doc.add_heading("Chapter One", level=2)
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "Table cell"
    doc.add_paragraph("Body")
    stream = BytesIO()
    doc.save(stream)
    result, _ = await parse_docx(monkeypatch, stream.getvalue(), output_format=fmt, remove_toc=enabled)
    text = result["markdown"] if fmt == "markdown" else "\n".join(item["text"] for item in result["json"])
    # Table captions carry the original outline. Count only document headings and paragraphs.
    paragraphs = text if fmt == "markdown" else "\n".join(item["text"] for item in result["json"] if item["layout_type"] != "table")
    assert ("Table of Contents" not in paragraphs) is enabled
    assert ("Chapter Two" not in text) is enabled
    assert paragraphs.count("Chapter One") == (1 if enabled else 2)
    assert text.index("Chapter One") < text.index("Table cell") < text.index("Body")
    if fmt == "json" and enabled:
        assert result["json"][0]["ck_type"] == "heading"


@pytest.mark.parametrize("fmt", ["json", "markdown"])
@pytest.mark.parametrize("enabled", [False, True])
async def test_docx_toc_without_outlines_uses_two_word_prefix(monkeypatch: pytest.MonkeyPatch, fmt: str, enabled: bool) -> None:
    doc = Document()
    for text in ["Contents", "Chapter One", "Chapter Two", "Chapter One", "Body text"]:
        doc.add_paragraph(text)
    stream = BytesIO()
    doc.save(stream)
    result, _ = await parse_docx(monkeypatch, stream.getvalue(), output_format=fmt, remove_toc=enabled)
    text = result["markdown"] if fmt == "markdown" else "\n".join(row["text"] for row in result["json"])
    assert ("Chapter Two" in text) is not enabled
    assert text.count("Chapter One") == (1 if enabled else 2)
    assert text.index("Chapter One") < text.index("Body text")
