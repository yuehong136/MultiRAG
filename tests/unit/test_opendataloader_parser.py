from __future__ import annotations

import json
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from PIL import Image
from sqlalchemy.orm import Session

import deepdoc.parser.opendataloader_parser as opendataloader_module
from api.db.db_models import TenantModel, TenantModelInstance, TenantModelProvider
from api.db.services.tenant_llm_service import TenantLLMService
from core.llm import OcrModel
from deepdoc.parser.opendataloader_parser import OpenDataLoaderParser
from tests.pdf_bbox_support import make_pdf


class _Response:
    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.text = "ok"

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict[str, Any]:
        return self._payload


def _parser() -> OpenDataLoaderParser:
    parser = OpenDataLoaderParser()
    parser.api_url = "http://opendataloader.local"
    return parser


def test_ocr_registry_exposes_opendataloader() -> None:
    assert OcrModel["OpenDataLoader"].__name__ == "OpenDataLoaderOcrModel"


def test_parse_pdf_posts_binary_and_preserves_structured_sections(monkeypatch: pytest.MonkeyPatch) -> None:
    parser = _parser()
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(opendataloader_module, "extract_pdf_outlines", lambda _source: [])
    monkeypatch.setattr(parser, "__images__", lambda *_args, **_kwargs: None)

    def fake_post(**kwargs: Any) -> _Response:
        calls.append(kwargs)
        return _Response(
            {
                "json_doc": {
                    "type": "paragraph",
                    "content": "Hello from OpenDataLoader",
                    "page_number": 1,
                    "bounding_box": [0, 0, 100, 20],
                },
                "md_text": None,
            }
        )

    monkeypatch.setattr(opendataloader_module.model_http, "post", fake_post)

    sections, tables = parser.parse_pdf("document.pdf", binary=b"%PDF", parse_method="pipeline", sanitize=True)

    assert sections == [("Hello from OpenDataLoader", "paragraph", "")]
    assert tables == []
    assert calls[0]["url"] == "http://opendataloader.local/v1/convert/file"
    assert calls[0]["files"]["files"] == ("document.pdf", b"%PDF", "application/pdf")
    assert calls[0]["data"] == {"sanitize": "true", "to_formats": '["json", "md"]'}


def test_parse_pdf_falls_back_to_markdown(monkeypatch) -> None:
    parser = _parser()
    monkeypatch.setattr(opendataloader_module, "extract_pdf_outlines", lambda _source: [])
    monkeypatch.setattr(parser, "__images__", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        opendataloader_module.model_http,
        "post",
        lambda **_kwargs: _Response({"json_doc": None, "md_text": "# Heading"}),
    )

    sections, tables = parser.parse_pdf("document.pdf", binary=BytesIO(b"%PDF"), parse_method="pipeline")

    assert sections == [("# Heading", "text", "")]
    assert tables == []


def test_crop_rejects_out_of_range_page_tag() -> None:
    parser = _parser()
    parser.page_images = [Image.new("RGB", (200, 300))]

    assert parser.crop("@@5\t10.0\t100.0\t20.0\t80.0##") is None


def test_opendataloader_env_config_creates_ocr_model(monkeypatch: pytest.MonkeyPatch, db: Session) -> None:
    monkeypatch.setenv("OPENDATALOADER_APISERVER", "http://opendataloader.local")
    saved: list[TenantModel | TenantModelInstance | TenantModelProvider] = []
    monkeypatch.setattr(db, "scalar", Mock(side_effect=["tenant-1", None]))
    monkeypatch.setattr(db, "scalars", Mock(return_value=[]))
    monkeypatch.setattr(db, "execute", Mock(return_value=SimpleNamespace(all=lambda: [])))
    monkeypatch.setattr(db, "add", saved.append)

    def flush() -> None:
        if saved and isinstance(saved[-1], TenantModel):
            saved[-1].id = "a" * 32

    monkeypatch.setattr(db, "flush", flush)
    assert TenantLLMService.ensure_opendataloader_from_env(db, "tenant-1") == "a" * 32
    provider, instance, model = saved
    assert isinstance(provider, TenantModelProvider) and isinstance(instance, TenantModelInstance) and isinstance(model, TenantModel)
    assert (provider.tenant_id, provider.provider_name) == ("tenant-1", "OpenDataLoader")
    assert (model.model_name, model.model_types, model.max_tokens) == ("opendataloader-from-env-1", ["ocr"], 0)
    assert model.instance_id == instance.id and model.provider_id == provider.id
    assert "http://opendataloader.local" in instance.api_key


def test_opendataloader_env_config_reuses_matching_model(monkeypatch: pytest.MonkeyPatch, db: Session) -> None:
    monkeypatch.setenv("OPENDATALOADER_APISERVER", "http://opendataloader.local")
    identifier = "a" * 32
    model = TenantModel(id=identifier, model_name="configured-odl", model_type=64, status="active")
    instance = TenantModelInstance(api_key='{"OPENDATALOADER_APISERVER": "http://opendataloader.local"}', status="active")
    provider = TenantModelProvider(status="active")
    monkeypatch.setattr(db, "scalar", Mock(side_effect=["tenant-1", provider]))
    monkeypatch.setattr(db, "execute", Mock(return_value=SimpleNamespace(all=lambda: [(model, instance, provider)])))
    add = Mock(side_effect=AssertionError("must reuse existing model"))
    monkeypatch.setattr(db, "add", add)
    assert TenantLLMService.ensure_opendataloader_from_env(db, "tenant-1") == identifier
    add.assert_not_called()


@pytest.mark.parametrize("shape", ["nested", "encoded", "document", "flat"])
def test_docling_content_is_located_in_rendered_page_window(monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    parser = _parser()
    parser.api_key = "fake-odl"
    binary = BytesIO(make_pdf(3))

    def source(origin: str, top: int, bottom: int) -> list[dict[str, Any]]:
        return [{"page_no": 1, "bbox": {"l": 10, "r": 160, "t": top, "b": bottom, "coord_origin": origin}}]

    # The second rendered page is 480 x 560. Positions in the sliced PDF
    # refer to its first page and are offset exactly once for the caller.
    doc = {
        "texts": [{"label": "page_header", "text": "ignored"}, {"label": "section_header", "text": "heading", "prov": source("TOPLEFT", 50, 100)}, {"label": "page_footer", "text": "ignored"}],
        "tables": [
            {
                "data": {
                    "num_rows": "2",
                    "num_cols": 2,
                    "table_cells": [
                        {"start_row_offset_idx": 0, "start_col_offset_idx": 0, "text": "<row>", "row_span": 2},
                        {"start_row_offset_idx": 0, "start_col_offset_idx": 1, "text": 42},
                        {"start_row_offset_idx": 1, "start_col_offset_idx": 0, "text": "covered"},
                        {"start_row_offset_idx": 1, "start_col_offset_idx": 1, "text": "B & D"},
                    ],
                },
                "prov": source("BOTTOMLEFT", 400, 320),
            }
        ],
        "pictures": [{"data": {"description": "a picture"}, "prov": source("TOPLEFT", 300, 360)}],
    }
    formats = {"nested": {"document": {"json_content": doc}}, "encoded": {"document": {"json_content": json.dumps(doc)}}, "document": {"document": doc}, "flat": doc}

    def post(**kwargs: Any) -> _Response:
        assert kwargs["url"] == "http://opendataloader.local/v1/convert/file"
        assert list(kwargs["files"]) == ["files"]
        assert kwargs["headers"] == {"Authorization": "Bearer fake-odl"}
        assert json.loads(kwargs["data"]["to_formats"]) == ["json", "md"]
        assert kwargs["data"]["sanitize"] == "false"
        return _Response(formats[shape])

    monkeypatch.setattr(opendataloader_module.model_http, "post", post)
    sections, tables = parser.parse_pdf("report.pdf", binary, page_from=1, page_to=2, parse_method="pipeline", sanitize=False)
    assert not binary.closed
    assert sections == [("heading", "section_header", "@@1\t10.0\t160.0\t50.0\t100.0##")]
    crop, positions = parser.crop(sections[0][-1], need_position=True)
    assert crop is not None and positions == [(1, 10, 160, 50, 100)]
    assert len(tables) == 2
    (img, markup), coords = tables[0]
    assert img is not None and img.size == (150, 80)
    assert markup == '<table><tr><td rowspan="2">&lt;row&gt;</td><td>42</td></tr><tr><td>B &amp; D</td></tr></table>'
    assert coords == [(1, 10, 160, 160, 240)]
    assert tables[1][0][1] == ["a picture"] and tables[1][1] == [(1, 10, 160, 300, 360)]


def test_docling_invalid_cells_and_provenance_do_not_break_other_content() -> None:
    cells = [{"text": None, "start_row_offset_idx": None, "col_span": "2"}, {"text": "hidden", "start_col_offset_idx": 1}, {"text": "skip", "row_span": "bad"}, {"text": 42, "start_col_offset_idx": 2}]
    assert opendataloader_module._element_html({"table_cells": cells, "num_rows": 10**9, "num_cols": "3"}) == '<table><tr><td colspan="2"></td><td>42</td></tr></table>'
    assert opendataloader_module._element_html({"num_cols": None, "table_cells": cells}) == ""
    assert (
        opendataloader_module._element_text({"cells": [{"row": 0, "row_index": 12, "content": "first"}, {"row": 1, "text": "second"}, {"row": "not numeric", "text": "zero"}]})
        == "first | zero\nsecond"
    )
    assert opendataloader_module._element_html({"html_content": "<table></table>"}) == "<table></table>"
    item = {"prov": [{"page_no": 1, "bbox": {"l": 10, "t": 100, "r": 200, "b": 150}}]}
    assert opendataloader_module._extract_docling_prov(item) == (1, [10, 150, 200, 100])
    assert opendataloader_module._extract_docling_prov(item, {1: 842.0}) == (1, [10, 692, 200, 742])
    assert opendataloader_module._extract_docling_prov({"prov": [None]}) == (None, None)
    assert opendataloader_module._extract_docling_prov({"prov": [{"page_no": "nan", "bbox": {}}]}) == (None, None)


def test_docling_bad_json_uses_markdown_but_explicit_failure_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    parser = _parser()
    responses = iter([{"document": {"json_content": "{", "md_content": "# fallback"}}, {"status": "failure", "md_text": "wrong"}, {}])
    monkeypatch.setattr(opendataloader_module.model_http, "post", lambda **_: _Response(next(responses)))
    assert parser.parse_pdf("doc.pdf", make_pdf(1)) == ([("# fallback", "")], [])
    with pytest.raises(RuntimeError, match="conversion failed"):
        parser.parse_pdf("doc.pdf", make_pdf(1))
    with pytest.raises(RuntimeError, match="No parsed"):
        parser.parse_pdf("doc.pdf", make_pdf(1))
