"""Round-trip custom Word styles and check the applications that use their hierarchy."""

from io import BytesIO

import pytest
from docx import Document
from docx.enum.style import WD_STYLE_TYPE

from core.app import laws, manual, qa
from core.flow.parser.parser import Parser
from core.nlp import BULLET_PATTERN, docx_question_level


def docx_bytes(rows: list[tuple[str, str]]) -> bytes:
    doc = Document()
    for index, (style_name, text) in enumerate(rows):
        if style_name not in doc.styles:
            style = doc.styles.add_style(style_name, WD_STYLE_TYPE.PARAGRAPH)
            # "Heading1" must survive the round trip distinct from Word's built-in "Heading 1".
            style.style_id = f"Custom{index}"
        doc.add_paragraph(text, style=style_name)
    with BytesIO() as stream:
        doc.save(stream)
        return stream.getvalue()


@pytest.mark.parametrize(
    ("name", "level"),
    [
        ("Heading", 1),
        ("Heading Title", 1),
        ("HeadingTitle", 1),
        ("Heading 1", 1),
        ("Heading 2", 2),
        ("Heading 9", 9),
        ("Heading 10", 10),
        ("Heading1", 1),
        ("Heading3", 3),
        ("Heading Custom 12 Bold", 12),
        ("Normal", 0),
        ("Custom 2", 0),
    ],
)
def test_heading_style_level_and_normalized_text(name: str, level: int) -> None:
    data = docx_bytes([(name, "  Some　title  ")])
    paragraph = Document(BytesIO(data)).paragraphs[0]
    assert paragraph.style.name == name
    assert docx_question_level(paragraph) == (level, "Some title")


def test_body_bullets_and_heading_precedence() -> None:
    data = docx_bytes([("Normal", "第二章 主题"), ("Normal", "正文"), ("HeadingTitle", "第一条 标题")])
    paragraphs = Document(BytesIO(data)).paragraphs
    assert [docx_question_level(p, 0) for p in paragraphs] == [(2, "第二章 主题"), (len(BULLET_PATTERN[0]) + 1, "正文"), (1, "第一条 标题")]


def test_custom_headings_drive_qa_manual_and_flow_hierarchy() -> None:
    data = docx_bytes([("Heading", "Parent"), ("Heading2", "Child"), ("Normal", "Body"), ("HeadingTitle", "Next"), ("Heading 10", "Detail"), ("Normal", "End")])
    assert Parser._extract_word_title_lines(Document(BytesIO(data))) == [(1, "Parent"), (2, "Child"), (0, "Body"), (1, "Next"), (10, "Detail"), (0, "End")]
    # Manual and QA treat levels above six as body text.
    sections, tables = manual.Docx()("manual.docx", data)
    assert not tables
    assert [text.split() for text, _ in sections] == [["Parent", "Child", "Body"], ["Next", "Detail", "End"]]
    chunks = qa.chunk("qa.docx", data, lang="English", callback=lambda *_: None)
    assert [chunk["content_with_weight"] for chunk in chunks] == ["Question: Parent\nChild\tAnswer: Body", "Question: Next\tAnswer: Detail\nEnd"]


def test_laws_custom_headings_preserve_table_parent() -> None:
    doc = Document(BytesIO(docx_bytes([("HeadingTitle", "Fees"), ("Heading2", "Renewal")])))
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "Rate"
    with BytesIO() as stream:
        doc.save(stream)
        chunks = laws.chunk("fees.docx", stream.getvalue(), callback=lambda *_: None)
    assert [chunk["content_with_weight"] for chunk in chunks] == ["Fees\nRenewal\n<table><tr><td>Rate</td></tr></table>"]
