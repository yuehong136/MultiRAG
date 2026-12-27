"""Run transfer encoding, charset and field selection through the ingestion dispatcher."""

from typing import Any

import pytest

from agent.canvas import Graph
from core.flow.parser.parser import FileService, Parser, ParserParam

_MIXED = "\r\n".join(
    [
        "Content-Type: multipart/mixed; boundary=outer",
        "",
        "--outer",
        "Content-Type: multipart/alternative; boundary=inner",
        "",
        "--inner",
        "Content-Type: text/plain; charset=utf-8",
        "Content-Transfer-Encoding: Base64",
        "",
        "6YKu",
        "5Lu2",
        "--inner",
        "Content-Type: text/html; charset=iso-8859-1",
        "Content-Transfer-Encoding: quoted-printable",
        "",
        "<p>caf=E9=",
        "=3D41</p>",
        "--inner--",
        "--outer",
        "Content-Type: text/plain",
        "Content-Transfer-Encoding: base64",
        "Content-Disposition: attachment; filename=note.txt",
        "",
        "bm90ZQ==",
        "--outer",
        "Content-Type: text/plain; charset=gb2312",
        "Content-Transfer-Encoding: quoted-printable",
        "Content-Disposition: attachment; filename=zh.txt",
        "",
        "=D6=D0=CE=C4",
        "--outer",
        "Content-Type: application/octet-stream",
        "Content-Transfer-Encoding: base64",
        "Content-Disposition: attachment; filename=empty.bin",
        "",
        "",
        "--outer--",
    ]
).encode()


async def parse_eml(monkeypatch: pytest.MonkeyPatch, raw: bytes, fields: list[str], output_format: str) -> dict[str, Any]:
    monkeypatch.setattr(FileService, "get_blob", lambda owner, file_id: raw)
    graph = Graph('{"components": {}}')
    graph._doc_id = ""
    param = ParserParam().update({"email": {"fields": fields, "output_format": output_format}})
    param.check()
    parser = Parser(graph, "Parser:initial", param)
    output = await parser.invoke(name="note.EML", file={"created_by": "owner", "id": "file"})
    assert "_ERROR" not in output and output["output_format"] == output_format
    return output


@pytest.mark.parametrize("fields", [["body", "attachments"], ["body"], ["attachments"]])
async def test_mime_fields(monkeypatch: pytest.MonkeyPatch, fields: list[str]) -> None:
    output = await parse_eml(monkeypatch, _MIXED, fields, "json")
    (row,) = output["json"]
    if "body" in fields:
        assert row["text"] == "邮件"
        assert row["text_html"] == "<p>café=41</p>"
    else:
        assert "text" not in row and "text_html" not in row
    if "attachments" in fields:
        assert row["attachments"] == [
            {"filename": "note.txt", "payload": "note"},
            {"filename": "zh.txt", "payload": "中文"},
            {"filename": "empty.bin", "payload": ""},
        ]
    else:
        assert "attachments" not in row


@pytest.mark.parametrize(
    ("transfer", "body", "expected"),
    [
        ("base64", "6YKu\r\n5Lu2", "邮件"),
        ("base64", "6YK u\t5Lu2", "邮件"),
        ("quoted-printable", "A=20B=3D41", "A B=41"),
        ("8bit", "邮件", "邮件"),
        ("base64", "bm90ZQ==!", "bm90ZQ==!"),
    ],
)
async def test_eml_single_part(monkeypatch: pytest.MonkeyPatch, transfer: str, body: str, expected: str) -> None:
    raw = f"Content-Type: text/plain; charset=utf-8\r\nContent-Transfer-Encoding: {transfer}\r\n\r\n{body}".encode()
    output = await parse_eml(monkeypatch, raw, ["body"], "text")
    assert f"text:{expected}\n" in output["text"]
