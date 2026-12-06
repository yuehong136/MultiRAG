from io import BytesIO

from docx import Document
from docx.document import Document as WordDocument

from core.app import laws


def chunk_texts(doc: WordDocument) -> list[str]:
    with BytesIO() as stream:
        doc.save(stream)
        chunks = laws.chunk("law.docx", stream.getvalue(), callback=lambda *_: None)
    return [chunk["content_with_weight"] for chunk in chunks]


def test_tables_follow_document_order_with_their_own_heading_path() -> None:
    doc = Document()
    doc.add_heading("Fee schedule", level=1)
    doc.add_paragraph("Introductory rates")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "Base rate"
    doc.add_heading("Registration", level=2)
    doc.add_paragraph("Before the table")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "Registration fee"
    doc.add_paragraph("After the table")
    doc.add_heading("Renewal", level=2)
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "Renewal fee"

    assert chunk_texts(doc) == [
        "Fee schedule\nIntroductory rates\n<table><tr><td>Base rate</td></tr></table>",
        "Fee schedule\nRegistration\nBefore the table\n<table><tr><td>Registration fee</td></tr></table>\nAfter the table",
        "Fee schedule\nRenewal\n<table><tr><td>Renewal fee</td></tr></table>",
    ]


def test_numbered_law_keeps_article_context_and_cell_boundaries() -> None:
    doc = Document()
    doc.add_paragraph("第一章 费用")
    doc.add_paragraph("第一条 办理费用")
    table = doc.add_table(rows=1, cols=4)
    table.cell(0, 0).merge(table.cell(0, 1)).text = "A < B & C"
    table.cell(0, 2).text = "同额"
    table.cell(0, 3).text = "同额"

    assert chunk_texts(doc) == ["第一章 费用\n第一条 办理费用\n<table><tr><td colspan='2'>A &lt; B &amp; C</td><td>同额</td><td>同额</td></tr></table>"]


def test_table_only_docx() -> None:
    doc = Document()
    table = doc.add_table(rows=2, cols=1)
    table.cell(0, 0).text = "Item"
    table.cell(1, 0).text = "Fee"

    assert chunk_texts(doc) == ["<table><tr><td>Item</td></tr><tr><td>Fee</td></tr></table>"]


def test_headingless_paragraphs_keep_their_chunk_boundaries() -> None:
    doc = Document()
    doc.add_paragraph("Before")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "Rate"
    doc.add_paragraph("After")

    assert chunk_texts(doc) == ["Before\n<table><tr><td>Rate</td></tr></table>", "After"]


def test_empty_docx() -> None:
    assert chunk_texts(Document()) == []
