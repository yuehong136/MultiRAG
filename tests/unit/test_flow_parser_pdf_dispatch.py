import json
from contextlib import nullcontext
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
import requests
from pypdf.errors import PdfReadError
from reportlab.pdfgen import canvas

from common import model_http
from core.flow.chunker.token_chunker import TokenChunker, TokenChunkerParam
from core.flow.parser import parser as flow
from core.flow.parser.parser import Parser, ParserParam
from deepdoc.parser.pdf_parser import RAGFlowPdfParser


def test_registered_pdf_id_precedes_residual_legacy_layout() -> None:
    layout = "previous@MinerU"
    registered_id = "1" * 32
    assert flow._pdf_method({"parse_method": registered_id, "layout_recognizer": layout}) == registered_id
    assert flow._pdf_method({"parse_method": "deepdoc", "layout_recognizer": layout}) == "mineru"


def pdf_fixture() -> bytes:
    buf = BytesIO()
    pdf = canvas.Canvas(buf, pagesize=(200, 100))
    for number in range(1, 4):
        if number != 2:
            pdf.drawString(10, 60, f"TEXT-{number}")
        pdf.showPage()
    pdf.save()
    return buf.getvalue()


def pipeline_parser(method: str, **options: Any) -> Parser:
    parser = Parser.__new__(Parser)
    param = ParserParam()
    param.setups = {"pdf": param.setups["pdf"] | {"parse_method": method} | options}
    param.check()
    parser._param = param
    parser._canvas = SimpleNamespace(_tenant_id="owner", _doc_id="")
    parser._id = "pdf"
    parser.callback = lambda *_args, **_kwargs: None
    return parser


@pytest.mark.parametrize("method", ["plain text", "plaintext", "plain_text"])
async def test_plain_pages_to_chunker(monkeypatch: pytest.MonkeyPatch, method: str) -> None:
    parser = pipeline_parser(method)
    monkeypatch.setattr(flow.FileService, "get_blob", lambda *_: pdf_fixture())
    await parser._invoke(name="input.pdf", file={"created_by": "reader", "id": "file"})
    items = parser.output("json")
    assert [(item["page_number"], item["text"].strip()) for item in items] == [(1, "TEXT-1"), (2, ""), (3, "TEXT-3")]
    meta = parser.output("file")
    assert meta["page_count"] == 3 and meta["parse_method"] == "plain_text" and meta["id"] == "file"
    chunker = TokenChunker.__new__(TokenChunker)
    chunker._id = "chunker"
    chunker.callback = parser.callback
    chunker._param = TokenChunkerParam()
    chunker._param.delimiter_mode = "one"
    await chunker._invoke(name="input.pdf", file=meta, output_format=parser.output("output_format"), json=items)
    assert chunker.output("chunks")[0]["text"].split() == ["TEXT-1", "TEXT-3"]


def test_plain_invalid_document_fails() -> None:
    parser = pipeline_parser("plain_text")
    with pytest.raises(PdfReadError):
        parser._pdf("invalid.pdf", b"not a PDF")


@pytest.mark.parametrize("fail", [False, True])
def test_vision_real_pages_and_blank_answer(monkeypatch: pytest.MonkeyPatch, fail: bool) -> None:
    parser = pipeline_parser("model:" + "a" * 32)
    monkeypatch.setattr(flow, "resolve_pdf_parser", lambda _tenant, ref: (ref, None))
    monkeypatch.setattr(flow, "db_connection", nullcontext)
    lookup = Mock(return_value={"llm_factory": "fixture"})
    monkeypatch.setattr(flow, "get_model_config_by_type_and_name", lookup)
    vision = Mock()
    vision.describe_with_prompt.side_effect = ["First", RuntimeError("private details") if fail else "", "Third"]
    monkeypatch.setattr(flow, "LLMBundle", Mock(return_value=vision))
    monkeypatch.setattr(RAGFlowPdfParser, "__init__", lambda _self: None)
    if fail:
        with pytest.raises(RuntimeError, match="Vision model failed"):
            parser._pdf("input.pdf", pdf_fixture())
        assert vision.describe_with_prompt.call_count == 2
        return
    parser._pdf("input.pdf", pdf_fixture())
    lookup.assert_called_once_with(None, "owner", "image2text", "model:" + "a" * 32)
    assert vision.describe_with_prompt.call_count == 3
    assert parser.output("file")["page_count"] == 3
    items = parser.output("json")
    assert [i["text"] for i in items] == ["First", "", "Third"]
    for i, item in enumerate(items, 1):
        assert item["page_number"] == i
        assert item["positions"] == item["_pdf_positions"] == [[i, 0, 200, 0, 100]]


@pytest.mark.parametrize(
    ("provider", "setup", "expected"),
    [
        ("PaddleOCR", {"paddleocr_algorithm": "PP-StructureV3"}, {"algorithm": "PP-StructureV3"}),
        ("OpenDataLoader", {"hybrid": "local", "image_output": "embed", "sanitize": False, "opendataloader_timeout": 42}, {"hybrid": "local", "image_output": "embed", "sanitize": False}),
        ("SoMark", {"somark_formula_format": "mathml", "somark_keep_header_footer": True}, {}),
        ("MinerU", {"mineru_backend": "vlm-http-client", "mineru_timeout_seconds": 23}, {"request_timeout": 23}),
    ],
)
def test_ocr_options_reach_registered_driver(monkeypatch: pytest.MonkeyPatch, provider: str, setup: dict[str, Any], expected: dict[str, Any]) -> None:
    model_id = "model:" + "a" * 32
    parser = pipeline_parser(model_id, **setup)
    lookup = Mock(return_value={"llm_factory": provider})
    monkeypatch.setattr(flow, "get_model_config_by_type_and_name", lookup)
    monkeypatch.setattr(flow, "resolve_pdf_parser", lambda _tenant, ref: (provider, ref))
    monkeypatch.setattr(flow, "db_connection", nullcontext)

    class Driver:
        mineru_backend = "pipeline"
        element_formats = {"image": "url"}
        feature_config = {"keep_header_footer": False}
        timeout = 600
        extract_positions = staticmethod(RAGFlowPdfParser.extract_positions)

        def parse_pdf(self, **kwargs: Any) -> tuple[list[tuple[str, str, str]], list[Any]]:
            assert kwargs["parse_method"] == "pipeline" and kwargs["binary"] == b"pdf"
            assert expected.items() <= kwargs.items()
            if provider == "MinerU":
                assert self.mineru_backend == "vlm-http-client"
            if provider == "SoMark":
                assert self.feature_config["keep_header_footer"] is True
                assert self.element_formats == {"image": "url", "formula": "mathml"}
            if provider == "OpenDataLoader":
                assert self.timeout == 42
            return [("Recognized", "text", "@@3\t1\t2\t3\t4##")], []

        def crop(self, *_args: Any) -> None:
            return None

    driver = Driver()
    monkeypatch.setattr(flow, "LLMBundle", Mock(return_value=SimpleNamespace(mdl=driver)))
    parser._pdf("sample.pdf", b"pdf")
    lookup.assert_called_once_with(None, "owner", "ocr", model_id)
    item = parser.output("json")[0]
    assert item["text"] == "Recognized" and item["_pdf_positions"] == [[3, 1, 2, 3, 4]]
    assert item["page_number"] == 3
    assert driver.timeout == 600 and driver.mineru_backend == "pipeline" and driver.feature_config == {"keep_header_footer": False}


def task_response(payload: dict[str, Any], status: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(payload).encode()
    response._content_consumed = True
    return response


@pytest.mark.parametrize("scenario", ["success", "wrong-id", "missing-id", "failure", "timeout"])
def test_mineru_json_task_protocol(monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
    from deepdoc.parser.mineru_parser import MinerUParser

    server = "http://mineru.invalid"
    monkeypatch.setenv("MINERU_API_KEY", "key")
    monkeypatch.setenv("MINERU_APISERVER", server)
    post = Mock(return_value=task_response({"data": {"task_id": "../oops" if scenario == "missing-id" else "task-1"}}, 202))
    get = Mock(
        side_effect=[
            task_response({"status": "pending"}, 202),
            task_response(
                {"task_id": "other" if scenario == "wrong-id" else "task-1", "status": "failed" if scenario == "failure" else "success", "results": {"document": {"md_content": "### Content"}}}
            ),
        ]
    )
    monkeypatch.setattr(model_http, "post", post)
    monkeypatch.setattr(model_http, "get", get)
    parser = MinerUParser(mineru_api=server)

    def parse() -> Any:
        return parser.parse_pdf("input.pdf", pdf_fixture(), parse_method="pipeline", request_timeout=0.05 if scenario == "timeout" else 5.0)

    if scenario == "success":
        sections, tables = parse()
        assert sections == [("### Content", "text", "")] and not tables
        assert get.call_count == 2
        assert get.call_args.args[0] == f"{server}/tasks/task-1/result"
        for call in [post.call_args, get.call_args]:
            assert call.kwargs["headers"]["Authorization"] == "Bearer key"
            assert call.kwargs["allow_redirects"] is False
    else:
        with pytest.raises((RuntimeError, TimeoutError), match=r"task ID|task failed|timed out"):
            parse()
        if scenario == "missing-id":
            get.assert_not_called()
    post.assert_called_once()
    assert post.call_args.kwargs["url"] == f"{server}/file_parse"
    assert post.call_args.kwargs["allow_private"] is True
    for call in get.call_args_list:
        assert call.kwargs["allow_private"] is True
        assert call.kwargs["allow_redirects"] is False


def test_docling_api_key_stays_on_configured_server(monkeypatch: pytest.MonkeyPatch) -> None:
    from deepdoc.parser.docling_parser import DoclingParser

    monkeypatch.setenv("DOCLING_SERVER_URL", "https://operator.invalid")
    monkeypatch.setenv("DOCLING_API_KEY", "key")
    post = Mock(side_effect=[task_response({"results": [{"text": "body"}]}) for _ in range(2)])
    monkeypatch.setattr(model_http, "post", post)
    parser = DoclingParser()
    for url in ["https://operator.invalid", "https://other.invalid"]:
        parser._parse_pdf_remote("sample.pdf", binary=b"pdf", docling_server_url=url)
    first, second = post.call_args_list
    assert first.kwargs["allow_private"] is True
    assert second.kwargs["allow_private"] is False
    assert first.kwargs["headers"] == {"Authorization": "Bearer key"}
    assert first.kwargs["allow_redirects"] is False
    assert "headers" not in second.kwargs


def test_paddleocr_local_bearer_algorithm_and_markdown(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.llm.ocr_model import PaddleOCROcrModel

    monkeypatch.delenv("PADDLEOCR_BASE_URL", raising=False)
    monkeypatch.delenv("PADDLEOCR_API_URL", raising=False)
    endpoint = "http://ocr.invalid/layout-parsing"
    config = {"paddleocr_api_url": endpoint, "paddleocr_access_token": "fixture", "paddleocr_auth_scheme": "Bearer"}
    post = Mock(return_value=task_response({"errorCode": 0, "result": {"layoutParsingResults": [{"markdown": {"text": "# Title"}}]}}))
    monkeypatch.setattr(model_http, "post", post)
    model = PaddleOCROcrModel(config, "fixture")
    sections, _ = model.parse_pdf("input.pdf", binary=pdf_fixture(), parse_method="pipeline", algorithm="PP-StructureV3")
    assert sections[0][0] == "# Title"
    assert post.call_args.args[0] == endpoint
    assert post.call_args.kwargs["allow_private"] is False
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer fixture"
    assert post.call_args.kwargs["json"]["algorithm"] == "PP-StructureV3"
    assert post.call_args.kwargs["allow_redirects"] is False
    for bad in ("Basic", "Bearer\nX-Other: bad", "bearer"):
        with pytest.raises(ValueError, match="token or Bearer"):
            PaddleOCROcrModel(config | {"paddleocr_auth_scheme": bad}, "fixture")
    assert post.call_count == 1


@pytest.mark.parametrize("mode", ["TCADP", "tcadp_parser", "tcadp parser"])
def test_tcadp_alias_forwards_format_and_positions(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    driver = Mock(outlines=[], page_images=[])
    driver.parse_pdf.return_value = ([("recognized", "@@2\t0\t100\t5\t20##")], [])
    constructor = Mock(return_value=driver)
    monkeypatch.setattr(flow, "TCADPParser", constructor)
    parser = pipeline_parser(mode, table_result_type="2", markdown_image_response_type="0")
    parser._pdf("sample.pdf", b"pdf")
    constructor.assert_called_once_with(table_result_type="2", markdown_image_response_type="0")
    assert parser.output("json")[0]["_pdf_positions"] == [[2, 0.0, 100.0, 5.0, 20.0]]


def test_laws_pipeline_pdf_removes_only_contents_and_respects_override(client: Any) -> None:
    buf = BytesIO()
    pdf = canvas.Canvas(buf, pagesize=(200, 100))
    for name in ("Contents", "Article 1", "Article 2"):
        pdf.bookmarkPage(name)
        pdf.addOutlineEntry(name, name, level=0)
        pdf.drawString(10, 60, name)
        pdf.showPage()
    pdf.save()

    # Feed real pages and bookmarks through the default postprocessor without
    # contacting a DeepDOC server or requiring OCR model weights.
    for override, expected in [(None, ["Article 1", "Article 2"]), (False, ["Contents", "Article 1", "Article 2"]), (None, ["Article 1", "Article 2"])]:
        dsl = client.get("/api/v1/pipelines/laws").json()["data"]["dsl"]
        config = dsl["components"]["Parser:HipSignsRhyme"]["obj"]["params"]["pdf"]
        assert config.pop("parse_method") == "DeepDOC"
        if override is not None:
            config["remove_toc"] = override
        parser = pipeline_parser("plain_text", **config)
        parser._pdf("laws.pdf", buf.getvalue())
        assert [item["text"].strip() for item in parser.output("json")] == expected


@pytest.mark.parametrize("method", ["plain_text", "plain text", "plaintext"])
def test_five_page_selection_keeps_original_numbers(method: str) -> None:
    from tests.pdf_bbox_support import make_pdf

    parser = pipeline_parser(method, pages=[[4, 4], [2, 2], [1, 2]])
    parser._pdf("input.pdf", make_pdf(5))
    output = parser.output("json")
    assert [row["page_number"] for row in output] == [1, 2, 4]
    for n, row in zip((1, 2, 4), output, strict=True):
        assert f"PAGE{n}" in row["text"]
    assert parser._param.setups["pdf"]["pages"] == [[1, 2], [4, 4]]


def test_remote_pdf_selection_is_rejected_before_document_transfer(monkeypatch: pytest.MonkeyPatch) -> None:
    http = Mock(side_effect=AssertionError("unexpected document transfer"))
    monkeypatch.setattr(requests.Session, "request", http)
    with pytest.raises(ValueError, match="pages"):
        parser = pipeline_parser("Docling", pages=[[2, 3]])
        parser._pdf("private.pdf", b"document bytes")
    http.assert_not_called()
    pipeline_parser("Docling", pages=[[1, 100000]])
    pipeline_parser("Docling", pages=[])
    with pytest.raises(ValueError, match="pages"):
        pipeline_parser("DeepDOC", pages=[[3, 1]])


def test_vision_page_selection_restricts_render_and_model_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    from pdfplumber.page import Page

    from tests.pdf_bbox_support import make_pdf

    rendered: list[int] = []
    render = Page.to_image

    def read(page: Page, *args: Any, **kwargs: Any) -> Any:
        rendered.append(page.page_number)
        return render(page, *args, **kwargs)

    monkeypatch.setattr(Page, "to_image", read)
    monkeypatch.setattr(flow, "resolve_pdf_parser", lambda _tenant, ref: (ref, None))
    monkeypatch.setattr(flow, "db_connection", nullcontext)
    monkeypatch.setattr(flow, "get_model_config_by_type_and_name", Mock(return_value={"llm_factory": "fixture"}))
    vision = Mock()
    vision.describe_with_prompt.side_effect = ["First", "", "Fourth"]
    monkeypatch.setattr(flow, "LLMBundle", Mock(return_value=vision))
    monkeypatch.setattr(RAGFlowPdfParser, "__init__", lambda _self: None)
    parser = pipeline_parser("model:" + "a" * 32, pages=[[4, 4], [1, 2], [2, 2]])
    parser._pdf("vision.pdf", make_pdf(5))
    assert rendered == [1, 2, 4] and vision.describe_with_prompt.call_count == 3
    assert [i["page_number"] for i in parser.output("json")] == [1, 2, 4]
    assert [i["positions"][0][0] for i in parser.output("json")] == [1, 2, 4]
    parser = pipeline_parser("model:" + "a" * 32, pages=[[6, 8]])
    parser._pdf("vision.pdf", make_pdf(5))
    assert not parser.output("json")
    assert rendered == [1, 2, 4] and vision.describe_with_prompt.call_count == 3


@pytest.mark.parametrize("method", ["docs@MinerU", "OCR@PaddleOCR", "alias@SoMark", "test@rev@OpenDataLoader"])
def test_named_remote_method_rejects_subset_during_validation(method: str) -> None:
    with pytest.raises(ValueError, match="pages"):
        pipeline_parser(method, lang="English", pages=[[1, 2], [4, 4]])
    pipeline_parser(method, lang="English", pages=[[1, 100000]])
    pipeline_parser(method, lang="English", pages=[])


def test_mistral_suffix_preserves_full_reference_without_hijacking_vision() -> None:
    for value in ("model@instance@Mistral OCR", "model@instance@MISTRAL OCR"):
        assert flow.resolve_pdf_parser("owner", value) == ("Mistral OCR", value)
        pipeline_parser(value, pages=[[2, 2]])
    raw = "pixtral@instance@Mistral"
    assert flow.resolve_pdf_parser("owner", raw) == (raw, None)


def test_pdf_tcadp_pipeline_retains_sparse_page_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    remote = Mock(outlines=[], page_images=[])
    remote.parse_pdf.return_value = ([("intro", "text", "@@1\t0\t0\t0\t0##"), ("data", "table", "@@7\t0\t0\t0\t0##"), ("unplaced", "text", "")], [])
    monkeypatch.setattr(flow, "TCADPParser", Mock(return_value=remote))
    parser = pipeline_parser("tcadp")
    parser._pdf("source.pdf", b"pdf")
    assert remote.parse_pdf.call_args.kwargs["parse_method"] == "pipeline"
    rows = parser.output("json")
    assert [row["doc_type_kwd"] for row in rows] == ["text", "table", "text"]
    assert [row.get("page_number") for row in rows] == [1, 7, None]
    assert rows[1]["positions"] == [[7, 0, 0, 0, 0]]
    assert "positions" not in rows[-1]
    assert parser.output("file")["page_count"] == 7
