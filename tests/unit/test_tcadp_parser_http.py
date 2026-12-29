"""Exercise the installed Tencent SDK with a test-owned HTTP adapter."""

from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import requests

from common import model_http
from deepdoc.parser.tcadp_parser import TencentCloudAPIClient


@pytest.fixture
def client() -> TencentCloudAPIClient:
    return TencentCloudAPIClient("fixture-id", "fixture-token", "ap-guangzhou")


def test_sdk_and_result_use_separate_checked_sessions(client: TencentCloudAPIClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    checked: list[str] = []
    calls: list[tuple[str, bool]] = []
    result_url = "https://result.example/ocr.zip?signature=fixture"

    def validate(url: str) -> tuple[str, str]:
        checked.append(url)
        return urlsplit(url).hostname or "", "192.0.2.20"

    def send(_adapter: Any, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        assert not kwargs["proxies"]
        assert kwargs["timeout"]
        host = urlsplit(request.url or "").hostname
        signed = bool(request.headers.get("Authorization"))
        calls.append((host or "", signed))
        response = requests.Response()
        response.status_code = 200
        response.encoding = "utf-8"
        if host == "lkeap.tencentcloudapi.com":
            response.headers["Content-Type"] = "text/event-stream"
            response.raw = BytesIO(('data: {"Progress":"100","DocumentRecognizeResultUrl":"' + result_url + '"}\n\n').encode())
        else:
            assert request.url == result_url
            response.raw = BytesIO(b"zip contents")
        return response

    monkeypatch.setattr(model_http, "assert_url_is_safe", validate)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    result = client.reconstruct_document_sse("PDF", file_base64="cGRm")
    assert result and result["DocumentRecognizeResultUrl"] == result_url
    names = [client.download_result_file(result_url, str(tmp_path)) for _ in range(2)]
    assert len(set(names)) == 2
    assert all(name and Path(name).read_bytes() == b"zip contents" for name in names)
    assert calls == [("lkeap.tencentcloudapi.com", True), ("result.example", False), ("result.example", False)]
    assert checked == ["https://lkeap.tencentcloudapi.com", "https://result.example", "https://result.example"]


@pytest.mark.parametrize("mode", ["redirect", "timeout", "untrusted"])
def test_failed_result_is_not_returned(client: TencentCloudAPIClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str, caplog: pytest.LogCaptureFixture) -> None:
    calls: list[str] = []

    def send(_adapter: Any, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        calls.append(request.url or "")
        response = requests.Response()
        response.raw = BytesIO()
        response.status_code = 302 if mode == "redirect" else 200
        response.headers["Location"] = "https://other.example/zip"

        def interrupted(chunk_size: int) -> Any:
            yield b"partial"
            raise requests.Timeout("private-signature")

        response.iter_content = interrupted
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    if mode != "untrusted":
        monkeypatch.setattr(model_http, "assert_url_is_safe", lambda _url: ("result.example", "192.0.2.20"))
    host = "127.0.0.1" if mode == "untrusted" else "result.example"
    target = f"https://{host}/download?private-signature"
    assert client.download_result_file(target, str(tmp_path)) is None
    assert calls == ([] if mode == "untrusted" else [target])
    assert not list(tmp_path.iterdir())
    assert "private-signature" not in caplog.text
