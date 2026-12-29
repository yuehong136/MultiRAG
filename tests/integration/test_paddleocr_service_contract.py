"""Real PostgreSQL configuration readback and HTTP wire contracts (no model inference)."""

import base64
import json
import secrets
import socket
import threading
import time
from collections.abc import Iterator
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from typing import Any, cast

import pytest
import sqlalchemy as sa
from PIL import Image
from pypdf import PdfReader, PdfWriter
from sqlalchemy.orm import Session

from api.db.db_models import TenantModel, TenantModelInstance, TenantModelProvider
from api.db.joint_services.tenant_model_service import get_model_config_by_id
from api.db.services import provider_verification
from common import settings
from common.exceptions import TaskCanceledException
from core.llm.ocr_model import PaddleOCROcrModel
from deepdoc.parser.paddleocr_parser import SUPPORTED_PADDLEOCR_ALGORITHMS, AlgorithmType
from tests.support.provider_instances import REAL_VERIFY_MODEL
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.resource_journal import ResourceJournal


@pytest.fixture
def ocr_wire_server(owned_model_http: None) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    calls: list[dict[str, Any]] = []
    jobs: dict[str, tuple[AlgorithmType, int, str]] = {}
    polls: dict[str, int] = {}

    def result_for(algorithm: AlgorithmType) -> dict[str, Any]:
        if algorithm in {"PP-OCRv5", "PP-OCRv6"}:
            return {"ocrResults": [{"prunedResult": {"rec_texts": ["First"], "rec_boxes": [[10, 20, 40, 80]]}}, {"prunedResult": {"rec_texts": ["Second"], "rec_boxes": [[18, 40, 80, 60]]}}]}
        return {
            "layoutParsingResults": [
                {"prunedResult": {"parsing_res_list": [{"block_content": "First", "block_label": "text", "block_bbox": [10, 20, 40, 80]}]}},
                {"prunedResult": {"parsing_res_list": [{"block_content": "Second", "block_label": "table", "block_bbox": [18, 40, 80, 60]}]}},
            ]
        }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            raw_body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/api/v2/ocr/jobs":
                multipart = BytesParser(policy=policy.default).parsebytes(f"Content-Type: {self.headers['Content-Type']}\r\nMIME-Version: 1.0\r\n\r\n".encode() + raw_body)
                parts = {part.get_param("name", header="content-disposition"): part for part in multipart.iter_parts()}
                algorithm = parts["model"].get_payload(decode=True).decode()
                assert algorithm in SUPPORTED_PADDLEOCR_ALGORITHMS
                media = parts["file"]
                raw_file = media.get_payload(decode=True)
                is_pdf = media.get_content_type() == "application/pdf"
                page_count = len(PdfReader(BytesIO(raw_file)).pages) if is_pdf else 1
                filename = media.get_filename() or ""
                calls.append(
                    {
                        "path": self.path,
                        "payload": json.loads(parts["optionalPayload"].get_payload(decode=True)),
                        "file": raw_file,
                        "model": algorithm,
                        "authorization": self.headers.get("Authorization"),
                        "platform": self.headers.get("Client-Platform"),
                        "filename": filename,
                        "type": media.get_content_type(),
                        "time": time.monotonic(),
                    }
                )
                if filename == "disconnect.png":
                    self.close_connection = True
                    return
                job_id = f"wire-{len(jobs)}"
                jobs[job_id] = cast(AlgorithmType, algorithm), page_count, filename
                self.emit(json.dumps({"code": 0, "data": {"jobId": job_id}}).encode())
                return
            body = json.loads(raw_body)
            calls.append({"path": self.path, "payload": body, "authorization": self.headers.get("Authorization")})
            result = result_for("PP-OCRv5" if self.path == "/ocr" else "PaddleOCR-VL")
            encoded = json.dumps({"errorCode": 0, "result": result}).encode()
            self.emit(encoded)

        def do_GET(self) -> None:
            job_id = self.path.rsplit("/", 1)[-1]
            calls.append({"path": self.path, "authorization": self.headers.get("Authorization"), "platform": self.headers.get("Client-Platform"), "time": time.monotonic()})
            if self.path.startswith("/api/v2/ocr/jobs/"):
                polls[job_id] = polls.get(job_id, 0) + 1
                _, _, filename = jobs[job_id]
                status = {"state": "done", "resultUrl": {"jsonUrl": f"http://127.0.0.1:{server.server_port}/results/{job_id}"}}
                if filename == "failed.png":
                    status = {"state": "failed"}
                elif filename == "expired.png":
                    status = {"state": "expired"}
                elif filename in {"timing.png", "cancel.png"} and polls[job_id] <= 2:
                    status = {"state": "pending"}
                self.emit(json.dumps({"code": 0, "data": status}).encode())
                return
            algorithm, page_count, filename = jobs[job_id]
            key, pages = next(iter(result_for(algorithm).items()))
            pages = pages[:page_count]
            if page_count == 3:
                rows = [
                    {"layoutParsingResults": [{"prunedResult": {"parsing_res_list": [{"block_content": "Header", "block_label": "title"}]}}], "ocrResults": [pages[0]]},
                    {"ocrResults": [{"prunedResult": {"rec_texts": [" ", " Second ", " Third "], "rec_boxes": [[2] * 4, [18, 40, 80, 60]]}}]},
                    {"layoutParsingResults": [{"prunedResult": {"parsing_res_list": []}}], "ocrResults": [pages[0]]},
                ]
                self.emit("\n".join(json.dumps({"result": row}) for row in rows).encode())
                return
            if filename == "empty.png":
                pages = [{"prunedResult": {"rec_texts": []}}]
            elif filename == "chunk.png":
                pages = [{"prunedResult": {"rec_texts": ["PaddleOCR recognized text from the selected tenant model"]}}]
            encoded = "\n".join(json.dumps({"errorCode": 0, "result": {key: [page]}}) for page in pages).encode()
            self.emit(encoded)

        def emit(self, encoded: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    journal = ResourceJournal("paddleocr-wire")
    for _ in range(10):
        port = 20000 + secrets.randbelow(29000)
        journal.event("reserve-listener", host="127.0.0.1", port=port)
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        except OSError:
            journal.event("occupied-listener", port=port)
        else:
            break
    else:
        raise RuntimeError("Could not allocate a loopback OCR fixture")
    journal.event("listener-allocated", host="127.0.0.1", port=port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()
        with socket.socket() as probe:
            probe.settimeout(1)
            assert probe.connect_ex(("127.0.0.1", port)) != 0
        journal.event("listener-cleanup-readback", host="127.0.0.1", port=port, absent=True)


@pytest.mark.parametrize("algorithm", SUPPORTED_PADDLEOCR_ALGORITHMS)
@pytest.mark.parametrize("protocol", ["sync", "job"])
def test_saved_model_roundtrip_and_pdf_http_contract(
    http: tuple[Any, ...], ocr_wire_server: tuple[str, list[dict[str, Any]]], algorithm: AlgorithmType, protocol: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "PaddleOCR", "llm": []}])
    monkeypatch.setattr(provider_verification, "verify_model", REAL_VERIFY_MODEL)
    base_url, calls = ocr_wire_server
    api_url = base_url + ("/api/v2/ocr/jobs" if protocol == "job" else "/ocr" if algorithm in {"PP-OCRv5", "PP-OCRv6"} else "/layout-parsing")
    config = {"paddleocr_api_url": api_url, "paddleocr_algorithm": algorithm, "paddleocr_access_token": "contract-test-token"}
    response = client.post(
        "/api/v1/providers/PaddleOCR/instances",
        json={"instance_name": "wire", "api_key": json.dumps(config), "model_ids": [], "custom_model": {"model_name": "wire-model", "model_types": ["ocr"], "max_tokens": 0}},
    )
    assert response.status_code == 200, response.text
    assert calls
    calls.clear()
    with Session(engine) as reader:
        row = reader.scalar(sa.select(TenantModel))
        assert row.model_types == ["ocr"] and row.max_tokens == 0
        assert reader.get(TenantModelProvider, row.provider_id).tenant_id == owner
        key = reader.get(TenantModelInstance, row.instance_id).api_key
        assert json.loads(key) == config
    model = PaddleOCROcrModel(key, "wire-model")
    pdf = PdfWriter()
    pdf.add_blank_page(width=200, height=300)
    pdf.add_blank_page(width=200, height=300)
    binary = BytesIO()
    pdf.write(binary)
    sections, tables = model.parse_pdf("wire.pdf", binary=binary.getvalue(), parse_method="pipeline", request_timeout=5)
    assert sections == [("First", "text", "@@1\t5.0\t20.0\t10.0\t40.0##"), ("Second", "text" if algorithm in {"PP-OCRv5", "PP-OCRv6"} else "table", "@@2\t9.0\t40.0\t20.0\t30.0##")]
    assert tables == []
    assert len(model.page_images) == 2
    cropped, positions = model.crop(sections[0][2], need_position=True)
    assert cropped is not None
    assert positions == [(0, 5, 20, 10, 40)]
    if protocol == "sync":
        assert len(calls) == 1
        assert calls[0]["path"] == ("/ocr" if algorithm in {"PP-OCRv5", "PP-OCRv6"} else "/layout-parsing")
        assert calls[0]["authorization"] == "token contract-test-token"
        assert base64.b64decode(calls[0]["payload"]["file"]) == binary.getvalue()
        assert calls[0]["payload"]["fileType"] == 0
    else:
        assert len(calls) == 3
        assert calls[0]["path"] == "/api/v2/ocr/jobs"
        assert calls[0]["model"] == algorithm
        assert calls[0]["file"] == binary.getvalue()
        assert all(call["authorization"] == "Bearer contract-test-token" and call["platform"] == "ragflow" for call in calls[:2])
        assert calls[-1]["path"].startswith("/results/")
        assert calls[-1]["authorization"] is None
    if algorithm in {"PP-OCRv5", "PP-OCRv6"}:
        assert "formatBlockContent" not in calls[0]["payload"]
        assert "prettifyMarkdown" not in calls[0]["payload"]
    elif algorithm == "PP-StructureV3":
        assert "restructurePages" not in calls[0]["payload"]


@pytest.mark.parametrize(
    "config",
    [
        {"paddleocr_api_url": "http://127.0.0.1", "paddleocr_algorithm": "OCR"},
        {"paddleocr_api_url": "not-a-url", "paddleocr_algorithm": "PP-OCRv5"},
        {"paddleocr_api_url": "http://127.0.0.1/api/v2/ocr/jobs", "paddleocr_algorithm": "PP-OCRv5"},
    ],
)
def test_invalid_configuration_is_rejected_without_persistence(http: tuple[Any, ...], config: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    client, _, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "PaddleOCR", "llm": []}])
    monkeypatch.setattr(provider_verification, "verify_model", REAL_VERIFY_MODEL)
    response = client.post(
        "/api/v1/providers/PaddleOCR/instances",
        json={"instance_name": "wire", "api_key": json.dumps(config), "model_ids": [], "custom_model": {"model_name": "wire-model", "model_types": ["ocr"], "max_tokens": 0}},
    )
    assert response.status_code == 400
    with Session(engine) as reader:
        for table in (TenantModel, TenantModelInstance, TenantModelProvider):
            assert reader.scalar(sa.select(sa.func.count()).select_from(table)) == 0


def test_cloud_catalog_saved_endpoint_image_and_pdf_ranges(http: tuple[Any, ...], ocr_wire_server: tuple[str, list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    client, owner, engine, _ = http
    from common.app_config import get_factory_llm_infos

    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    monkeypatch.setattr(provider_verification, "verify_model", REAL_VERIFY_MODEL)
    available = client.get("/api/v1/providers", params={"available": "true", "page_size": 100})
    assert available.status_code == 200
    item = next(item for item in available.json()["data"]["items"] if item["name"] == "PaddleOCR")
    assert item["url"] == {"default": "https://paddleocr.aistudio-app.com"}
    base, calls = ocr_wire_server
    monkeypatch.setenv("PADDLEOCR_BASE_URL", "https://do-not-contact.invalid")
    config = {"paddleocr_base_url": base, "paddleocr_algorithm": "PP-OCRv6", "paddleocr_access_token": "controlled"}
    response = client.post(
        "/api/v1/providers/PaddleOCR/instances",
        json={"instance_name": "wire", "api_key": json.dumps(config), "custom_model": {"model_name": "wire-model", "model_types": ["ocr"], "max_tokens": 0}},
    )
    assert response.status_code == 200, response.text
    with Session(engine) as reader:
        model_id = reader.scalar(sa.select(TenantModel.id))
        saved = get_model_config_by_id(reader, model_id, tenant_id=owner, model_type="ocr")
        assert json.loads(saved["api_key"]) == config
    declared = client.get("/api/v1/providers/PaddleOCR/models").json()["data"]["items"]
    assert {"PaddleOCR-VL-1.6", "PP-OCRv6"} <= {entry["model_name"] for entry in declared}
    selection = client.get("/api/v1/models")
    assert selection.status_code == 200
    assert any(model["id"] == model_id for model in selection.json()["data"]["items"])
    model = PaddleOCROcrModel(saved["api_key"], saved["llm_name"], base_url=saved["api_base"])
    calls.clear()

    image = BytesIO()
    Image.new("RGB", (100, 70)).save(image, "PNG")
    path = tmp_path / "sample.png"
    journal = ResourceJournal("paddleocr-path")
    journal.event("reserve-image", path=str(path))
    try:
        path.write_bytes(image.getvalue())
        assert model.parse_image(path) == "First"
    finally:
        path.unlink(missing_ok=True)
        journal.event("image-cleanup", path=str(path), absent=not path.exists())
    assert model.parse_image("bytes.png", image.getvalue()) == "First"
    assert model.parse_image("empty.png", image.getvalue()) == ""
    for state in ("failed", "expired"):
        with pytest.raises(RuntimeError, match=state):
            model.parse_image(f"{state}.png", image.getvalue())
    assert calls[0]["filename"] == "sample.png" and calls[0]["type"] == "image/png"
    assert calls[0]["file"] == image.getvalue()
    assert calls[2]["authorization"] is None and calls[2]["platform"] is None

    # The picture worker resolves the same persisted tenant selection.
    from core.app import picture

    monkeypatch.setattr(picture, "db_connection", lambda: Session(engine))
    assert picture._try_paddleocr_image("bytes.png", image.getvalue(), owner, {"layout_recognize": model_id}, lambda *_args: None) == "First"

    calls.clear()
    with PdfWriter() as writer, BytesIO() as pdf:
        for width in (200, 205, 210, 215):
            writer.add_blank_page(width=width, height=300)
        writer.write(pdf)
        full_pdf = pdf.getvalue()
    sections, _ = model.parse_pdf("wire.pdf", binary=full_pdf, from_page=2, to_page=4)
    assert calls[0]["type"] == "application/pdf"
    upload = PdfReader(BytesIO(calls[0]["file"]))
    assert [int(page.mediabox.width) for page in upload.pages] == [210, 215]
    assert [section[0] for section in sections] == ["First", "Second"]
    assert model.crop(sections[0][1], need_position=True)[1] == [(2, 5, 20, 10, 40)]
    assert model.crop(sections[1][1], need_position=True)[1] == [(3, 9, 40, 20, 30)]

    sections, _ = model.parse_pdf("wire.pdf", binary=full_pdf, from_page=1, to_page=4, parse_method="pipeline")
    assert sections == [
        ("Header", "title", "@@1\t0.0\t0.0\t0.0\t0.0##"),
        ("Second", "text", "@@2\t9.0\t40.0\t20.0\t30.0##"),
        ("Third", "text", "@@2\t0.0\t0.0\t0.0\t0.0##"),
        ("First", "text", "@@3\t5.0\t20.0\t10.0\t40.0##"),
    ]
    assert model.crop(sections[-1][2], need_position=True)[1] == [(3, 5, 20, 10, 40)]


def test_cloud_image_polling_intervals_and_local_cancellation(ocr_wire_server: tuple[str, list[dict[str, Any]]]) -> None:
    base, calls = ocr_wire_server
    model = PaddleOCROcrModel({"paddleocr_base_url": base, "paddleocr_access_token": "controlled", "paddleocr_algorithm": "PP-OCRv6"}, "wire-model")
    png = BytesIO()
    Image.new("RGB", (10, 10)).save(png, "PNG")
    assert model.parse_image("timing.png", png.getvalue(), request_timeout=15) == "First"
    submit, first, second, third, result = calls
    assert first["time"] - submit["time"] < 2
    assert second["time"] - first["time"] >= 3
    assert third["time"] - second["time"] >= 4.5
    assert result["authorization"] is None
    calls.clear()

    def progress(_progress: float, message: str) -> None:
        if "waiting" in message:
            raise TaskCanceledException("controlled cancellation")

    with pytest.raises(TaskCanceledException):
        model.parse_image("cancel.png", png.getvalue(), callback=progress)
    assert len(calls) == 2


def test_picture_chunk_uses_tenant_ocr_and_survives_transport_failure(http: tuple[Any, ...], ocr_wire_server: tuple[str, list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch) -> None:
    from core.app import picture

    client, owner, engine, _ = http
    base, calls = ocr_wire_server
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "PaddleOCR", "llm": []}])
    monkeypatch.setattr(provider_verification, "verify_model", REAL_VERIFY_MODEL)
    config = {"paddleocr_base_url": base, "paddleocr_algorithm": "PP-OCRv6", "paddleocr_access_token": "controlled"}
    response = client.post(
        "/api/v1/providers/PaddleOCR/instances",
        json={"instance_name": "picture", "api_key": json.dumps(config), "custom_model": {"model_name": "picture-model", "model_types": ["ocr"], "max_tokens": 0}},
    )
    assert response.status_code == 200
    with Session(engine) as reader:
        model_id = reader.scalar(sa.select(TenantModel.id))
        assert get_model_config_by_id(reader, model_id, tenant_id=owner, model_type="ocr")["llm_name"] == "picture-model"

    monkeypatch.setattr(picture, "db_connection", lambda: Session(engine))
    image = BytesIO()
    Image.new("RGB", (90, 42)).save(image, "PNG")
    progress: list[tuple[float | None, str]] = []
    local_calls: list[tuple[int, ...]] = []

    def local_ocr(data: Any) -> list[Any]:
        local_calls.append(data.shape)
        return [(None, ("  local text  ", 0.99))]

    def callback(prog: float | None = None, msg: str = "") -> None:
        progress.append((prog, msg))

    monkeypatch.setattr(picture, "_get_ocr", lambda: local_ocr)
    for filename, reference, expected, requests, local in [
        ("short.png", model_id, "First", 3, False),
        ("chunk.png", "PaddleOCR", "PaddleOCR recognized text from the selected tenant model", 3, False),
        ("disconnect.png", model_id, "local text", 1, True),
        ("failed.png", model_id, "local text", 2, True),
        ("empty.png", model_id, "local text", 3, True),
    ]:
        calls.clear()
        progress.clear()
        local_calls.clear()
        chunks = picture.chunk(filename, image.getvalue(), owner, "English", callback, parser_config={"layout_recognize": reference, "image_context_size": 3})
        assert [chunk["content_with_weight"] for chunk in chunks] == [expected]
        assert chunks[0]["doc_type_kwd"] == "image" and chunks[0]["image"].size == (90, 42)
        assert len(calls) == requests and calls[0]["file"] == image.getvalue() and calls[0]["model"] == "PP-OCRv6"
        assert local_calls == ([(42, 90, 3)] if local else [])
        assert not any(prog is not None and prog < 0 for prog, _ in progress)
        assert sum(msg.startswith("[WARN]") for _, msg in progress) == (1 if len(expected) <= 32 else 0)

    calls.clear()
    assert picture._try_paddleocr_image("other.png", image.getvalue(), "other-tenant", {"layout_recognize": model_id}, callback) == ""
    assert not calls
    with Session(engine) as reader:
        assert reader.scalars(sa.select(TenantModel.id)).all() == [model_id]

    with Session(engine) as db:
        instance_id = db.get(TenantModel, model_id).instance_id
        db.get(TenantModelInstance, instance_id).status = "inactive"
        db.commit()
    for selector in (model_id, "0" * 32, "invalid", False):
        assert picture._try_paddleocr_image("inactive.png", image.getvalue(), owner, {"layout_recognize": selector}, callback) == ""
        assert not calls
    with Session(engine) as reader:
        assert reader.get(TenantModelInstance, instance_id).status == "inactive"
        assert reader.get(TenantModel, model_id).status == "active"
