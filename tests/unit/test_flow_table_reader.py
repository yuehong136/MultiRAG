"""Exercise spreadsheet dispatch through Parser.invoke with in-memory storage."""

import csv
from io import BytesIO
from typing import Any
from zipfile import ZipFile

import pytest
from openpyxl import Workbook

from core.flow.parser import parser as flow
from core.flow.parser.table_rows import parse_table_rows
from core.flow.pipeline import Pipeline
from core.utils.table_metadata import TABLE_ROW_KEY


def _workbook(*sheets: dict[str, Any]) -> bytes:
    book = Workbook()
    for i, entries in enumerate(sheets):
        sheet = book.create_sheet() if i else book.active
        assert sheet is not None
        for coordinate, value in entries.items():
            sheet[coordinate] = value
    output = BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


async def _read(monkeypatch: pytest.MonkeyPatch, name: str, blob: bytes, **setup: Any) -> dict[str, Any]:
    monkeypatch.setattr(flow.FileService, "get_blob", lambda *_: blob)
    graph = Pipeline({"components": {}}, tenant_id="owner")
    monkeypatch.setattr(graph, "callback", lambda *args, **kwargs: None)
    settings = {"output_format": "json", "suffix": ["csv", "tsv", "xlsx", "xls"], **setup}
    param = flow.ParserParam().update({"spreadsheet": settings})
    param.check()
    parser = flow.Parser(graph, "Parser:sheet", param)
    result = await parser.invoke(name=name, file={"created_by": "owner", "id": "input"})
    assert not result.get("_ERROR"), result.get("_ERROR")
    return result


@pytest.mark.parametrize(("extension", "sep"), [("csv", ","), ("TSV", "\t")])
async def test_delimited_parser_routes_structured_rows(monkeypatch: pytest.MonkeyPatch, extension: str, sep: str) -> None:
    body = '\nitem,item,item_2\nkeep,"two\nlines",001\n\nkeep,other,001'.replace(",", sep).replace("\n", "\r\n").encode("utf-8-sig")
    result = await _read(monkeypatch, f"rows.{extension}", body, column_mode="manual", column_roles={"item": "indexing", "item_3": "metadata"})
    assert result["output_format"] == "json"
    assert result["json"] == [
        {"text": "- item: keep\n- item_2: 001", "doc_type_kwd": "text", "chunk_data": {"item_3": "two\nlines", "item_2": "001"}, TABLE_ROW_KEY: "0:2"},
        {"text": "- item: keep\n- item_2: 001", "doc_type_kwd": "text", "chunk_data": {"item_3": "other", "item_2": "001"}, TABLE_ROW_KEY: "0:5"},
    ]


async def test_xlsx_parser_keeps_sheet_coordinates_and_sparse_types(monkeypatch: pytest.MonkeyPatch) -> None:
    workbook = _workbook(
        {},
        {"A3": "code", "C3": "code", "D3": "code_2", "A5": "001", "B5": False, "C5": 0, "D5": 3.25, "A6": "#N/A", "B6": "=2+2", "C7": "private"},
        {"A1": "other", "A2": True},
    )
    result = await _read(monkeypatch, "rows.xlsx", workbook, column_mode="auto", column_roles={"code": "indexing", "code_3": "metadata"})
    assert result["json"] == [
        {"text": "- code: 001\n- Column_2: false\n- code_2: 3.25", "doc_type_kwd": "text", "chunk_data": {"Column_2": False, "code_3": 0, "code_2": 3.25}, TABLE_ROW_KEY: "1:4"},
        {"text": "Row 6", "doc_type_kwd": "text", "chunk_data": {"code_3": "private"}, TABLE_ROW_KEY: "1:6"},
        {"text": "- other: true", "doc_type_kwd": "text", "chunk_data": {"other": True}, TABLE_ROW_KEY: "2:1"},
    ]
    assert result["json"][0]["chunk_data"]["Column_2"] is False
    assert type(result["json"][0]["chunk_data"]["code_3"]) is int


def test_malformed_delimited_file_never_publishes_partial_rows() -> None:
    with pytest.raises(csv.Error):
        parse_table_rows("rows.csv", b'title,secret\nvisible,1\nother,"unterminated', {"column_roles": {"secret": "metadata"}})


def test_xlsx_sparse_endpoints_and_limits() -> None:
    book = _workbook({"XFD1": "edge", "XFD1048576": 2})
    assert parse_table_rows("edge.xlsx", book, {}) == [
        {"text": "- edge: 2", "doc_type_kwd": "text", "chunk_data": {"edge": 2}, TABLE_ROW_KEY: "0:1048575"},
    ]
    for old, bad in [(b"XFD", b"XFE"), (b"1048576", b"1048577")]:
        output = BytesIO()
        with ZipFile(BytesIO(book)) as source, ZipFile(output, "w") as target:
            for path in source.namelist():
                data = source.read(path)
                target.writestr(path, data.replace(old, bad) if path.endswith("sheet1.xml") else data)
        with pytest.raises(ValueError, match="Invalid XLSX"):
            parse_table_rows("invalid.xlsx", output.getvalue(), {})
    with pytest.raises(ValueError, match="worksheet limits"):
        parse_table_rows("invalid.csv", b"," * 16384, {})


async def test_html_and_ordinary_json_remain_distinct(monkeypatch: pytest.MonkeyPatch) -> None:
    book = _workbook({"A1": "title", "A2": "visible"})
    ordinary = await _read(monkeypatch, "sample.xlsx", book)
    assert ordinary["json"] == [{"text": "title：visible", "doc_type_kwd": "text"}]
    html = await _read(monkeypatch, "sample.xlsx", book, output_format="html", column_mode="auto")
    assert html["output_format"] == "html" and "<td>visible</td>" in html["html"]
    assert not html.get("json")


@pytest.mark.parametrize("method", ["TCADP parser", " tcadp ", "TCADP_PARSER", " tcadp Parser "])
async def test_tc_adp_and_legacy_xls_keep_their_readers(monkeypatch: pytest.MonkeyPatch, method: str) -> None:
    class Remote:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def check_installation(self) -> bool:
            return True

        def parse_pdf(self, **kwargs: Any) -> tuple[list[tuple[str, str]], list[str]]:
            assert kwargs["file_type"] == "XLSX"
            return [("remote", "")], []

    monkeypatch.setattr(flow, "TCADPParser", Remote)
    external = await _read(monkeypatch, "remote.xlsx", b"remote", column_mode="manual", parse_method=method)
    assert external["json"] == [{"text": "remote", "doc_type_kwd": "text"}]
    monkeypatch.setattr(flow, "ExcelParser", lambda: lambda _blob: ["legacy"])
    legacy = await _read(monkeypatch, "older.xls", b"binary", column_mode="auto")
    assert legacy["json"] == [{"text": "legacy", "doc_type_kwd": "text"}]
