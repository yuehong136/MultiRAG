"""Keep provider page selection and original-file output positions aligned."""

import base64
import json
import zipfile
from contextlib import nullcontext
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from pypdf import PdfReader
from sqlalchemy.orm import Session

from core.app import naive
from deepdoc.parser import docling_parser, mineru_parser, opendataloader_parser
from tests.pdf_bbox_support import make_pdf


def _text_by_page(source: bytes) -> list[str]:
    with PdfReader(BytesIO(source)) as reader:
        return [page.extract_text().splitlines()[0] for page in reader.pages]


@pytest.mark.parametrize("model", ["Docling", "OpenDataLoader", "PaddleOCR", "TCADP Parser", "Plain Text"])
def test_general_chunker_sends_each_page_once(monkeypatch: pytest.MonkeyPatch, db: Session, model: str) -> None:
    binary = make_pdf(5)
    uploads: list[list[str]] = []

    def docling_post(_url: str, json: dict[str, Any], **kwargs: Any) -> Any:
        pages = _text_by_page(base64.b64decode(json["sources"][0]["base64_string"]))
        uploads.append(pages)
        return SimpleNamespace(status_code=200, json=lambda: {"chunks": [{"text": text} for text in pages]})

    def odl_post(**kwargs: Any) -> Any:
        assert kwargs["url"] == "http://odl.invalid/v1/convert/file"
        pages = _text_by_page(kwargs["files"]["files"][1])
        uploads.append(pages)
        nodes = [
            {"type": "paragraph", "text": text + " contains original source text with a page position.", "page_number": page, "bounding_box": [30, 40, 80, 60]} for page, text in enumerate(pages, 1)
        ]
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {"json_doc": {"children": nodes}})

    def tcadp_parse(_parser: Any, *, binary: bytes, file_start_page: int, file_end_page: int, **kwargs: Any) -> tuple[Any, Any]:
        pages = _text_by_page(binary)[file_start_page - 1 : file_end_page]
        uploads.append(pages)
        return [(page, "") for page in pages], []

    def paddle_parse(*, binary: bytes, from_page: int, to_page: int, **kwargs: Any) -> tuple[Any, Any]:
        pages = _text_by_page(binary)[from_page:to_page]
        uploads.append(pages)
        return [(page, "") for page in pages], []

    odl = opendataloader_parser.OpenDataLoaderParser()
    odl.api_url = "http://odl.invalid"
    paddle = SimpleNamespace(parse_pdf=paddle_parse, crop=lambda *_args, **_kwargs: (None, []), remove_tag=lambda text: text)
    monkeypatch.setattr(naive, "db_connection", lambda: nullcontext(db))
    monkeypatch.setattr(naive, "get_model_config_by_type_and_name", lambda *_args: {})
    monkeypatch.setattr(naive, "LLMBundle", lambda *_args, **_kwargs: SimpleNamespace(mdl=odl if model == "OpenDataLoader" else paddle))
    monkeypatch.setenv("DOCLING_SERVER_URL", "http://docling.invalid")
    monkeypatch.setattr(docling_parser.DoclingParser, "check_installation", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(naive.TCADPParser, "check_installation", lambda _self: True)
    monkeypatch.setattr(naive.TCADPParser, "parse_pdf", tcadp_parse)
    if model == "PaddleOCR":
        monkeypatch.setattr(naive, "resolve_pdf_parser", lambda *_args: ("PaddleOCR", "paddle"))
    if model == "Docling":
        monkeypatch.setattr(docling_parser.model_http, "post", docling_post)
    elif model == "OpenDataLoader":
        monkeypatch.setattr(opendataloader_parser.model_http, "post", odl_post)

    chunks = []
    for start, stop in [(0, 2), (2, 4), (4, 5)]:
        chunks.extend(
            naive.chunk(
                "report.pdf",
                binary,
                from_page=start,
                to_page=stop,
                lang="English",
                callback=lambda *_args: None,
                tenant_id="tenant",
                parser_config={"layout_recognize": model, "chunk_token_num": 0},
                opendataloader_llm_name="odl",
            )
        )
    emitted = " ".join(chunk["content_with_weight"] for chunk in chunks)
    for page in range(1, 6):
        assert emitted.count(f"PAGE{page}") == 1
    if model != "Plain Text":
        assert uploads == [["PAGE1", "PAGE2"], ["PAGE3", "PAGE4"], ["PAGE5"]]
    if model == "OpenDataLoader":
        assert {page for chunk in chunks for page in chunk["page_num_int"]} == {1, 2, 3, 4, 5}


@pytest.mark.parametrize("table_enable", [None, True, False])
def test_mineru_one_upload_preserves_body_and_selected_tables(monkeypatch: pytest.MonkeyPatch, db: Session, table_enable: bool | None) -> None:
    parser = mineru_parser.MinerUParser(mineru_api="http://mineru.invalid")
    binary = make_pdf(5)
    requests: list[dict[str, Any]] = []
    code_text = "x <tag> & y preserves source code and brackets verbatim."
    table_html = "<table><tr><td>First cell contains original source text</td><td>Second cell contains original source text</td></tr></table>"
    outputs = [
        {"type": "text", "page_idx": 0, "bbox": [100, 100, 200, 200], "text": code_text},
        {"type": "text", "page_idx": 1, "bbox": [0, 0, 200, 200], "text": "Excluded gap"},
        {"type": "table", "page_idx": 2, "bbox": [100, 100, 700, 300], "table_body": table_html},
    ]

    def post(**kwargs: Any) -> Any:
        requests.append(kwargs["data"])
        assert kwargs["files"]["files"][1].read() == binary
        archive = BytesIO()
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.writestr("report/auto/report_content_list.json", json.dumps(outputs))
        archive.seek(0)
        response = MagicMock(status_code=200)
        response.__enter__.return_value = response
        response.headers = {"Content-Type": "application/zip"}
        response.raw = archive
        return response

    monkeypatch.setattr(mineru_parser.model_http, "post", post)
    monkeypatch.setattr(naive, "resolve_pdf_parser", lambda *_args: ("MinerU", "mineru-test"))
    monkeypatch.setattr(naive, "db_connection", lambda: nullcontext(db))
    monkeypatch.setattr(naive, "get_model_config_by_type_and_name", lambda *_args: {})
    monkeypatch.setattr(naive, "LLMBundle", lambda *_args, **_kwargs: SimpleNamespace(mdl=parser))
    config: dict[str, Any] = {"layout_recognize": "MinerU", "chunk_token_num": 0, "pages": [(2, 3), (4, 5)]}
    if table_enable is not None:
        config["mineru_table_enable"] = table_enable
    chunks = naive.chunk(
        "report.pdf",
        binary,
        from_page=1,
        to_page=4,
        lang="English",
        callback=lambda *_args: None,
        tenant_id="tenant",
        vision_model=None,
        parser_config=config,
    )
    assert len(requests) == 1 and (requests[0]["start_page_id"], requests[0]["end_page_id"]) == (1, 3)
    assert requests[0]["table_enable"] is (table_enable is not False)
    assert len(chunks) == 2
    body, table = sorted(chunks, key=lambda chunk: chunk["page_num_int"][0])
    assert body["page_num_int"] == [2] and body["content_with_weight"].strip() == code_text
    assert table["page_num_int"] == [4] and "Excluded gap" not in table["content_with_weight"]
    if table_enable is False:
        assert "First cell contains original source text\tSecond cell" in table["content_with_weight"] and not table.get("doc_type_kwd")
    else:
        assert table["content_with_weight"] == table_html and table["doc_type_kwd"] == "table"


def test_pdf_media_context_uses_the_same_original_page_as_the_table() -> None:
    from core.nlp import append_context2table_image4pdf

    sections = [("Context from this page.", "@@1\t0.0\t20.0\t5.0\t8.0##")]
    positions = [(4, 0, 20, 30, 40)]
    tables = [((None, "Positioned table"), positions), ((None, "Unpositioned table"), [])]
    result = append_context2table_image4pdf(sections, tables, 10, section_page_offset=4)

    assert result[0] == ((None, "Context from this page.Positioned table"), positions)
    assert result[1] == tables[1]


@pytest.mark.parametrize("pages,expected", [([], [1, 2]), ([(2, 3)], [1])])
def test_mineru_cross_page_archive_honors_page_window(monkeypatch: pytest.MonkeyPatch, pages: list[tuple[int, int]], expected: list[int]) -> None:
    parser = mineru_parser.MinerUParser(mineru_api="http://mineru.invalid")
    archive = BytesIO()
    data = [{"type": "table", "page_idx": 0, "bbox": [100, 100, 900, 900], "table_body": "<table><tr><td>first row</td><td>second row</td></tr></table>"}]
    regions = [
        {"page_idx": i, "page_size": [200, 400], "para_blocks": [{"type": "table", "bbox": [20, 40, 180, 360] if i == 0 else [20, 0, 180, 80], "content": text}]}
        for i, text in enumerate(("first row", "second row"))
    ]
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("report/auto/report_content_list.json", json.dumps(data))
        zipped.writestr("report/auto/report_middle.json", json.dumps({"pdf_info": regions}))
    archive.seek(0)

    def post(**kwargs: Any) -> Any:
        form = kwargs["data"]
        assert (form["start_page_id"], form["end_page_id"], form["return_middle_json"]) == (1, 2, True)
        response = MagicMock(status_code=200)
        response.__enter__.return_value = response
        response.headers = {"Content-Type": "application/zip"}
        response.raw = archive
        return response

    monkeypatch.setattr(mineru_parser.model_http, "post", post)
    try:
        sections, tables = parser.parse_pdf("report.pdf", make_pdf(4), parse_method="naive", page_from=1, page_to=3, parser_config={"mineru_table_enable": True, "pages": pages})
        assert not sections and len(tables) == 1
        assert [position[0] for position in tables[0][1]] == expected
        assert tables[0][1][0][1:] == pytest.approx((48, 432, 56, 504))
        if len(expected) == 2:
            assert tables[0][1][1][1:] == pytest.approx((36, 324, 0, 120))
    finally:
        for image in parser.page_images:
            image.close()
