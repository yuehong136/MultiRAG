from io import BytesIO
from typing import Any

import pytest
from openpyxl import Workbook

from agent.component import component_class
from core.flow.parser.table_rows import parse_table_rows
from core.flow.pipeline import Pipeline
from core.utils.table_metadata import TABLE_ROW_KEY, aggregate_table_doc_metadata


def _xlsx(*sheets: list[list[Any]]) -> bytes:
    book = Workbook()
    for index, rows in enumerate(sheets):
        sheet = book.create_sheet() if index else book.active
        assert sheet is not None
        for row in rows:
            sheet.append(row)
    output = BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


@pytest.mark.parametrize("mode", ["manual", "auto", ""])
@pytest.mark.parametrize("extension", ["csv", "tsv", "xlsx"])
def test_header_roles_and_physical_keys(mode: str, extension: str) -> None:
    source = [
        [],
        [" ", ""],
        ["name", "name", "name_2", "name", "name_4"],
        ["Alice", "Engineer", "Team A", "Paris", "North"],
        [],
        ["Alice", "Designer", "Team A", "Paris", "North"],
        ["", "private"],
        [" ", " "],
    ]
    sep = "\t" if extension == "tsv" else ","
    blob = _xlsx(source) if extension == "xlsx" else "\r\n".join(sep.join(row) for row in source).encode("utf-8-sig")
    setup = {
        "column_mode": mode,
        "column_roles": {"name": "indexing", "name_3": "metadata", "name_5": "vectorize", "name_4": "both"},
        "column_names": ["name_4", "name_3"],
    }
    text = "- name: Alice\n- name_2: Team A\n- name_5: Paris\n- name_4: North"
    assert parse_table_rows(f"headers.{extension}", blob, setup) == [
        {"text": text, "doc_type_kwd": "text", "chunk_data": {"name_3": "Engineer", "name_2": "Team A", "name_4": "North"}, TABLE_ROW_KEY: "0:3"},
        {"text": text, "doc_type_kwd": "text", "chunk_data": {"name_3": "Designer", "name_2": "Team A", "name_4": "North"}, TABLE_ROW_KEY: "0:5"},
        {"text": "Row 6", "doc_type_kwd": "text", "chunk_data": {"name_3": "private"}, TABLE_ROW_KEY: "0:6"},
    ]


def test_sparse_sheets_preserve_typed_scalars_and_skip_errors() -> None:
    blob = _xlsx(
        [],
        [["empty"]],
        [
            ["code", "", "number", "active", "empty", "amount", "note", "Column_9"],
            ["001", None, 0, False, " ", 1.25, "  a,b  ", None, "tail"],
            ["0", "false"],
            ["#N/A", "=1/0", None, "#VALUE!"],
        ],
        [["title"], ["Alice"]],
    )
    rows = parse_table_rows("sheet.XLSX", blob, {"column_roles": {"title": "vectorize"}})
    assert rows == [
        {
            "text": "- code: 001\n- number: 0\n- active: false\n- amount: 1.25\n- note:   a,b  \n- Column_9_2: tail",
            "doc_type_kwd": "text",
            "chunk_data": {"code": "001", "number": 0, "active": False, "amount": 1.25, "note": "  a,b  ", "Column_9_2": "tail"},
            TABLE_ROW_KEY: "2:1",
        },
        {"text": "- code: 0\n- Column_2: false", "doc_type_kwd": "text", "chunk_data": {"code": "0", "Column_2": "false"}, TABLE_ROW_KEY: "2:2"},
        {"text": "- title: Alice", "doc_type_kwd": "text", "chunk_data": {}, TABLE_ROW_KEY: "3:1"},
    ]
    assert type(rows[0]["chunk_data"]["number"]) is int
    assert rows[0]["chunk_data"]["active"] is False


async def test_table_projection_survives_chunker_tokenizer_and_aggregation(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = Pipeline({"components": {}}, tenant_id="owner", language="English")
    monkeypatch.setattr(graph, "callback", lambda *args, **kwargs: None)
    setup = {"column_mode": "manual", "column_roles": {"title": "indexing", "code": "metadata", "note": "both"}}
    rows = parse_table_rows("rows.csv", b'title,code,note\nvisible,001,"a,b\nc"\nvisible,002,"a,b\nc"\n', setup)
    table = component_class("TableChunker")(graph, "TableChunker", component_class("TableChunkerParam")())
    result = await table.invoke(name="rows.csv", output_format="json", json=rows)
    assert not result.get("_ERROR"), result.get("_ERROR")
    params = component_class("TokenizerParam")()
    params.search_method = ["full_text"]
    tokenized = await component_class("Tokenizer")(graph, "Tokenizer", params).invoke(**result)
    assert not tokenized.get("_ERROR"), tokenized.get("_ERROR")
    chunks = tokenized["chunks"]
    assert [ck[TABLE_ROW_KEY] for ck in chunks] == ["0:1", "0:3"]
    for chunk in chunks:
        assert chunk["text"] == "- title: visible\n- note: a,b\nc"
        assert chunk["content_ltks"] and "001" not in chunk["content_ltks"] and "002" not in chunk["content_ltks"]
        assert "title" not in chunk["chunk_data"]
    assert aggregate_table_doc_metadata(chunks, {"Parser:one": {"spreadsheet": setup}}) == {"code": ["001", "002"], "note": ["a,b\nc"]}


@pytest.mark.parametrize("blob", [b"", b"\n  \n", b"heading\n"])
def test_empty_table_returns_no_rows(blob: bytes) -> None:
    assert parse_table_rows("empty.csv", blob, {}) == []


@pytest.mark.parametrize("setup", [{"column_mode": "unknown"}, {"column_roles": "metadata"}, {"column_roles": {"name": None}}, {"column_roles": {"name": "unknown"}}])
def test_bad_roles_never_fall_back_to_public_text(setup: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="column"):
        parse_table_rows("rows.csv", b"name\nprivate", setup)
