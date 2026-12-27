import time
from typing import Any

import pytest

from common import time_utils
from core.app import qa
from deepdoc.parser import html_parser


def test_milliseconds_and_iso_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time_utils, "current_timestamp", lambda: 1704067200000)
    for value in (None, ""):
        assert time_utils.timestamp_to_date(value) == time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(1704067200))
    assert time_utils.timestamp_to_date(0) == time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(0))
    assert time_utils.format_iso_8601_to_ymd_hms("2024-060T12:30:22Z") == "2024-02-29 12:30:22"
    assert time_utils.format_iso_8601_to_ymd_hms("bad") == "bad"


def test_fragment_without_implicit_body(monkeypatch: pytest.MonkeyPatch) -> None:
    original = html_parser.BeautifulSoup

    def fragment(value: str, parser: str) -> Any:
        return original(value, "html.parser")

    monkeypatch.setattr(html_parser, "BeautifulSoup", fragment)
    chunks = html_parser.RAGFlowHtmlParser.parser_txt("Lead<h1>Title</h1><script>bad</script><p>Fragment</p>", 512)
    text = " ".join(chunks)
    assert "Lead" in text and "# Title" in text and "Fragment" in text and "bad" not in text


@pytest.mark.parametrize(("data", "rows"), [(b"Q1,A1\nQ2,A2", [1, 2]), (b'Q1,"a\nb"\ncontinued\nQ2,A2', [3, 4])])
def test_csv_line_numbers(monkeypatch: pytest.MonkeyPatch, data: bytes, rows: list[int]) -> None:
    monkeypatch.setattr(qa.rag_tokenizer, "tokenize", str)
    monkeypatch.setattr(qa.rag_tokenizer, "fine_grained_tokenize", str)
    chunks = qa.chunk("q.csv", binary=data, lang="English", callback=lambda *args: None)
    assert [chunk["top_int"][0] for chunk in chunks] == rows
    if b"continued" in data:
        assert "a\nb\ncontinued" in chunks[0]["content_with_weight"]


@pytest.mark.parametrize(
    ("data", "content", "lines"),
    [
        (
            b'first,one\r\n"second,\r\nquestion","two\t""words""\r\ncontinued"\r\nthird,three\r\n',
            ["Question: first\tAnswer: one", 'Question: second,\nquestion\tAnswer: two\t"words"\ncontinued', "Question: third\tAnswer: three"],
            [1, 4, 5],
        ),
        (
            b'first,one\n"second\nquestion",two\ntwo continued\nthird,three',
            ["Question: first\tAnswer: one", "Question: second\nquestion\tAnswer: two\ntwo continued", "Question: third\tAnswer: three"],
            [1, 4, 5],
        ),
        (b'"quoted, field"\t"line 1\n\nline 3"', ["Question: quoted, field\tAnswer: line 1\n\nline 3"], [3]),
    ],
)
def test_csv_quoted_record_spans(data: bytes, content: list[str], lines: list[int]) -> None:
    chunks = qa.chunk("questions.csv", binary=data, lang="English", callback=lambda *_: None)
    assert [chunk["content_with_weight"] for chunk in chunks] == content
    assert [chunk["top_int"][0] for chunk in chunks] == lines


def test_qa_docx_combines_only_consecutive_equal_cells() -> None:
    from io import BytesIO

    from docx import Document

    document = Document()
    document.add_heading("Before", level=1)
    document.add_paragraph("First answer")
    table = document.add_table(rows=0, cols=4)
    for values in [("A", "B", "A", "C"), ("A", "A", "B", "A"), ("", "", " ", ""), ("X", "X", "X", "X")]:
        for cell, value in zip(table.add_row().cells, values, strict=True):
            cell.text = value
    document.add_heading("After", level=1)
    document.add_paragraph("Last answer")
    stream = BytesIO()
    document.save(stream)
    html = (
        "<table><tr><td>A</td><td>B</td><td>A</td><td>C</td></tr>"
        "<tr><td colspan='2'>A</td><td>B</td><td>A</td></tr>"
        "<tr><td colspan='2'></td><td> </td><td></td></tr>"
        "<tr><td colspan='4'>X</td></tr></table>"
    )
    _, tables = qa.Docx()("example.docx", stream.getvalue())
    assert tables == [((None, html), "")]
    chunks = qa.chunk("example.docx", binary=stream.getvalue(), lang="English", callback=lambda *_: None)
    assert [chunk["content_with_weight"] for chunk in chunks] == [html, "Question: Before\tAnswer: First answer", "Question: After\tAnswer: Last answer"]
