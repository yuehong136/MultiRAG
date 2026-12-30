"""Controlled HTTP for both Mistral OCR transfer modes; no supplier calls."""

import base64
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
import requests
from PIL import Image
from reportlab.pdfgen import canvas

from deepdoc.parser.mistral_parser import MistralParser


@pytest.fixture
def pdf() -> bytes:
    out = BytesIO()
    writer = canvas.Canvas(out, pagesize=(120, 80))
    for i in range(4):
        writer.setFillColorRGB(int(i == 0), int(i == 1), int(i == 3))
        writer.rect(0, 0, 120, 80, stroke=0, fill=1)
        writer.showPage()
    writer.save()
    return out.getvalue()


def _block(kind: str, text: str = "") -> dict[str, Any]:
    return {"type": kind, "content": text, "top_left_x": 180, "top_left_y": 100, "bottom_right_x": -4, "bottom_right_y": 20}


class Endpoint:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None, bytes]] = []
        self.pages: list[Any] = [
            {"index": 3, "dimensions": {"width": 240, "height": 160}, "blocks": [_block("image"), _block("image", "a map"), {"type": "image"}]},
            {
                "index": 0,
                "dimensions": {"width": 240, "height": 160},
                "blocks": [_block("header", "hidden"), _block("title", "Title"), _block("table", "<table>HTML</table>"), _block("odd", "other"), _block("footer", "foot")],
            },
            {"index": 1, "markdown": "fallback"},
        ]
        self.responses: dict[str, tuple[int, Any]] = {
            "/v1/models": (200, {"data": []}),
            "/v1/files": (201, {"id": "f-1"}),
            "/v1/files/f-1/url?expiry=24": (200, {"url": "https://private.test/file?signature=SECRET"}),
            "/v1/ocr": (200, {"pages": self.pages}),
            "/v1/files/f-1": (200, {"deleted": True}),
        }
        self.base = ""

    def parser(self, **kwargs: Any) -> MistralParser:
        return MistralParser(self.base, "SECRET", **kwargs)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Endpoint]:
    endpoint = Endpoint()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def handle_request(self) -> None:
            data = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            endpoint.calls.append((self.command, self.path, self.headers.get("Authorization"), data))
            status, reply = endpoint.responses.get(self.path, (404, "unknown SECRET"))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Location", "/v1/models")
            self.end_headers()
            self.wfile.write(reply if isinstance(reply, bytes) else json.dumps(reply).encode())

        do_POST = do_GET = do_DELETE = handle_request

    with HTTPServer(("127.0.0.1", 0), Handler) as http:
        endpoint.base = f"http://127.0.0.1:{http.server_port}/v1"
        monkeypatch.setenv("MISTRAL_OCR_BASE_URL", endpoint.base)
        thread = threading.Thread(target=http.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield endpoint
        finally:
            http.shutdown()
            thread.join(2)
            assert not thread.is_alive()


def test_probe_uses_only_models_and_rejects_untrusted_destination(server: Endpoint, monkeypatch: pytest.MonkeyPatch) -> None:
    assert not MistralParser(server.base).check_installation()[0]
    assert not MistralParser(server.base + "?key=SECRET", "SECRET").check_installation()[0]
    assert not server.calls
    assert server.parser().check_installation() == (True, "")
    assert server.calls == [("GET", "/v1/models", "Bearer SECRET", b"")]
    server.responses["/v1/models"] = (401, "SECRET")
    ok, error = server.parser().check_installation()
    assert not ok and "401" in error and "SECRET" not in error
    monkeypatch.delenv("MISTRAL_OCR_BASE_URL")
    assert not server.parser().check_installation()[0]
    assert len(server.calls) == 2


def test_position_layout_crop_and_page_selection(server: Endpoint, pdf: bytes) -> None:
    parser = server.parser(model="explicit", inline_max_bytes=len(pdf))
    result, tables = parser.parse_pdf("file.pdf", BytesIO(pdf), pages=[[4, 4], [2, 2], [1, 2]], parse_method="pipeline")
    assert tables == []
    assert [row[:2] for row in result] == [("Title", "text"), ("<table>HTML</table>", "table"), ("other", "text"), ("fallback", "text"), ("image 1", "image"), ("a map", "image")]
    assert result[-1][2] == "@@4\t0.0\t90.0\t10.0\t50.0##"
    preview, pos = parser.crop(result[-1][2], 1, need_position=True)
    assert isinstance(preview, Image.Image) and preview.size == (90, 40) and preview.getpixel((10, 10)) == (0, 0, 255)
    assert pos == [(3, 0, 90, 10, 50)]
    assert parser.crop("@@3\t0\t90\t10\t50##") is None
    assert len(server.calls) == 1
    method, path, auth, body = server.calls[0]
    assert (method, path, auth) == ("POST", "/v1/ocr", "Bearer SECRET")
    assert json.loads(body) == {
        "model": "explicit",
        "pages": [0, 1, 3],
        "include_blocks": True,
        "include_image_base64": False,
        "table_format": "html",
        "document": {"type": "document_url", "document_url": "data:application/pdf;base64," + base64.b64encode(pdf).decode("ascii")},
    }


def test_default_sections_and_optional_description(server: Endpoint, pdf: bytes, tmp_path: Path) -> None:
    filename = tmp_path / "test.pdf"
    filename.write_bytes(pdf)
    server.pages[1]["blocks"].extend([_block("equation", "eq"), _block("code", "code")])

    class VLM:
        def describe_with_prompt(self, image: bytes, prompt: str) -> str:
            assert Image.open(BytesIO(image)).size == (90, 40) and prompt
            return "blue"

    sections, _ = server.parser(keep_header_footer=True).parse_pdf(filename, vision_model=VLM())
    assert [p[0] for p in sections[:7]] == ["hidden", "Title", "<table>HTML</table>", "other", "foot", "eq", "code"]
    assert all(text.startswith("blue@@4") and not tag for text, tag in sections[-2:])
    assert "pages" not in json.loads(server.calls[0][3])

    class Offline:
        def describe_with_prompt(self, image: bytes, prompt: str) -> str:
            raise RuntimeError("unavailable")

    result, _ = server.parser().parse_pdf(filename, binary=pdf, parse_method="manual", vision_model=Offline())
    assert [row[0] for row in result[-2:]] == ["image 1", "a map"]
    assert [row[1] for row in result[3:5]] == ["equation", "code"]


def test_worker_intersection_with_document_and_empty_range(server: Endpoint, pdf: bytes) -> None:
    parser = server.parser()
    assert parser.parse_pdf("x", pdf, pages=[[9, 10]]) == ([], [])
    with pytest.raises(ValueError, match="pages"):
        parser.parse_pdf("x", pdf, pages=[[2, 1]])
    assert not server.calls
    server.pages[1:] = []
    result, _ = parser.parse_pdf("x", pdf, from_page=2, to_page=999, pages=[[4, 10]])
    assert json.loads(server.calls[0][3])["pages"] == [3]
    assert result[0][0].startswith("image 1@@4")


def test_upload_signed_recognition_and_cleanup(server: Endpoint, pdf: bytes) -> None:
    server.parser(inline_max_bytes=len(pdf) - 1).parse_pdf("nested/file.pdf", pdf)
    assert [call[0] for call in server.calls] == ["POST", "GET", "POST", "DELETE"]
    assert all(call[2] == "Bearer SECRET" for call in server.calls)
    upload = server.calls[0][3]
    assert b'filename="file.pdf"' in upload and b"purpose" in upload and b"ocr" in upload and pdf in upload
    assert json.loads(server.calls[2][3])["document"] == {"type": "document_url", "document_url": "https://private.test/file?signature=SECRET"}
    assert server.calls[-1][1] == "/v1/files/f-1"


@pytest.mark.parametrize(
    ("path", "status", "value", "deleted"),
    [
        ("/v1/files", 400, "SECRET", False),
        ("/v1/files", 200, {}, False),
        ("/v1/files", 200, {"id": "../path/SECRET"}, False),
        ("/v1/files/f-1/url?expiry=24", 200, {"url": "file:///SECRET"}, True),
        ("/v1/files/f-1/url?expiry=24", 503, "SECRET", True),
        ("/v1/ocr", 429, "SECRET", True),
        ("/v1/ocr", 302, "SECRET", True),
        ("/v1/ocr", 200, b"SECRET", True),
        ("/v1/files/f-1", 200, {"deleted": False}, True),
        ("/v1/files/f-1", 403, "SECRET", True),
    ],
)
def test_fail_closed_no_leak_and_no_redirect(server: Endpoint, pdf: bytes, path: str, status: int, value: Any, deleted: bool, caplog: pytest.LogCaptureFixture) -> None:
    server.responses[path] = (status, value)
    if status == 429:
        server.responses["/v1/files/f-1"] = (503, "SECRET")
    with pytest.raises(RuntimeError) as caught:
        server.parser(inline_max_bytes=0).parse_pdf("SECRET", pdf)
    assert all(marker not in str(caught.value) + caplog.text for marker in ("SECRET", "private.test", server.base, "%PDF"))
    assert sum(c[0] == "DELETE" for c in server.calls) == int(deleted)
    assert all(c[1] != "/v1/models" for c in server.calls)
    if status == 429:
        assert "429" in str(caught.value)


@pytest.mark.parametrize("pages", [[], [{"index": 3}, {"index": 3}], [{"index": -1}], [{"index": 1}], [{"index": False}], [{}]])
def test_unrequested_duplicate_or_malformed_pages(server: Endpoint, pdf: bytes, pages: list[dict]) -> None:
    server.responses["/v1/ocr"] = (200, {"pages": pages})
    with pytest.raises(RuntimeError, match="Mistral OCR"):
        server.parser().parse_pdf("x", pdf, pages=[[4, 4]])


def test_early_cancellation_and_timeout(server: Endpoint, pdf: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    def stop(progress: float, msg: str) -> None:
        if progress > 0.2:
            raise InterruptedError("cancelled")

    with pytest.raises(InterruptedError):
        server.parser(inline_max_bytes=1).parse_pdf("x", pdf, callback=stop)
    assert [c[0] for c in server.calls] == ["POST", "DELETE"]

    def timeout(*args: Any, **kwargs: Any) -> None:
        assert kwargs["timeout"] == 4
        raise requests.Timeout("SECRET")

    monkeypatch.setattr(requests.Session, "request", staticmethod(timeout))
    with pytest.raises(RuntimeError, match=r"^Mistral OCR recognition failed$"):
        server.parser(timeout=4).parse_pdf("x", pdf)


@pytest.mark.parametrize("strategy", ["naive", "book", "manual", "laws", "paper", "one", "presentation"])
def test_document_strategies_reach_registered_parser(strategy: str, server: Endpoint, pdf: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import nullcontext
    from importlib import import_module
    from types import SimpleNamespace

    from core.app import naive

    implementation = import_module("core.app." + strategy)
    reference = "a" * 32

    def lookup(owner: str, value: str) -> tuple[str, str]:
        assert owner == "owner" and value == reference
        return "Mistral OCR", reference

    def configured(db: Any, owner: str, kind: str, selected: str) -> dict[str, Any]:
        assert owner == "owner" and selected == reference and kind == "ocr"
        return {"llm_factory": "Mistral OCR"}

    monkeypatch.setattr(implementation, "resolve_pdf_parser", lookup)
    monkeypatch.setattr(naive, "db_connection", lambda: nullcontext(None))
    monkeypatch.setattr(naive, "get_model_config_by_type_and_name", configured)
    monkeypatch.setattr(naive, "LLMBundle", lambda *args, **kwargs: SimpleNamespace(mdl=server.parser()))
    server.pages[:] = [
        {"index": 3, "dimensions": {"width": 240, "height": 160}, "blocks": [_block("text", "Selected paragraph on the fourth document page."), _block("text", "Another selected paragraph.")]}
    ]
    chunks = implementation.chunk(
        "demo.pdf",
        binary=pdf,
        from_page=3,
        to_page=4,
        lang="English",
        callback=lambda *args, **kwargs: None,
        tenant_id="owner",
        parser_config={"layout_recognize": reference, "chunk_token_num": 128, "delimiter": "\\n"},
        vision_model=None,
    )
    assert len(server.calls) == 1 and json.loads(server.calls[0][-1])["pages"] == [3]
    assert any("Selected" in row["content_with_weight"] for row in chunks), chunks
    if strategy == "presentation":
        assert [x["page_num_int"] for x in chunks] == [[4], [4]]


@pytest.mark.parametrize("status", [201, 202, 204, 206])
def test_models_probe_requires_exact_success(server: Endpoint, status: int) -> None:
    server.responses["/v1/models"] = (status, {"data": [], "diagnostic": "SECRET"})
    ok, message = server.parser().check_installation()
    assert not ok and str(status) in message and "SECRET" not in message
    assert server.calls == [("GET", "/v1/models", "Bearer SECRET", b"")]


@pytest.mark.parametrize(("configured", "expected"), [(3, 3), (60, 10)])
def test_models_probe_caps_timeout(server: Endpoint, monkeypatch: pytest.MonkeyPatch, configured: int, expected: int) -> None:
    calls = []

    def timeout(method: str, url: str, **kwargs: Any) -> None:
        calls.append((method, url, kwargs["timeout"], kwargs["allow_redirects"]))
        raise requests.Timeout("SECRET")

    monkeypatch.setattr(requests.Session, "request", staticmethod(timeout))
    ok, message = server.parser(timeout=configured).check_installation()
    assert not ok and "SECRET" not in message
    assert calls == [("GET", server.base + "/models", expected, False)]
