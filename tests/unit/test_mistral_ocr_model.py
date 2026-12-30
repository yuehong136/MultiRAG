"""Mistral's PDF model has its own tenant-bound bearer and capability."""

import json
from http.server import BaseHTTPRequestHandler
from typing import Any

import pytest
from PIL import Image

from core.llm import CvModel, OcrModel
from core.llm.cv import MistralCV
from core.llm.ocr_model import MistralOcrModel
from tests.support.provider_instances import registered_provider


@pytest.mark.parametrize(
    "value",
    [
        "document-key",
        {"api_key": "document-key"},
        json.dumps({"api_key": "document-key"}),
        json.dumps({"MISTRAL_OCR_API_KEY": "document-key"}),
        {"api_key": {"api_key": "document-key"}},
    ],
)
def test_mistral_ocr_preserves_supplied_secret(value: str | dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MISTRAL_OCR_API_KEY", "process-key")
    monkeypatch.setenv("MISTRAL_OCR_BASE_URL", "https://process.invalid")
    assert OcrModel["Mistral OCR"] is MistralOcrModel
    assert "Mistral" not in OcrModel
    model = MistralOcrModel(value)
    assert (model.model, model.api_key, model.base_url) == ("mistral-ocr-latest", "document-key", "https://api.mistral.ai/v1")
    assert model.table_format == "html" and not model.keep_header_footer


def test_mistral_ocr_options_and_private_endpoint() -> None:
    key = {"api_key": {"api_key": "fixture", "mistral_ocr_base_url": "https://private.invalid/ocr-v1/"}, "MISTRAL_OCR_TABLE_FORMAT": "markdown", "mistral_ocr_keep_header_footer": "on"}
    model = MistralOcrModel(key)
    assert model.base_url == "https://private.invalid/ocr-v1" and model.table_format == "markdown" and model.keep_header_footer
    assert key["api_key"] == {"api_key": "fixture", "mistral_ocr_base_url": "https://private.invalid/ocr-v1/"}
    with pytest.raises(ValueError, match="Conflicting"):
        MistralOcrModel(key, base_url="https://other.invalid")


@pytest.mark.parametrize("key", ["", "  ", "[1]", "{", {}, {"api_key": True}, {"api_key": "fixture", "mistral_ocr_keep_header_footer": "maybe"}])
def test_mistral_ocr_does_not_substitute_process_credentials(key: str | dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MISTRAL_OCR_API_KEY", "process-key")
    with pytest.raises(ValueError, match="Mistral OCR"):
        MistralOcrModel(key)


@pytest.mark.parametrize(("lang", "prompt"), [("Chinese", "请用中文"), ("English", "Please describe")])
@pytest.mark.asyncio
async def test_mistral_vision_isolated_from_pdf(lang: str, prompt: str, owned_model_http: None) -> None:
    calls: list[tuple[str, bool, dict[str, Any]]] = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers["Authorization"] == "Bearer fixture", body))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {
                        "id": "answer",
                        "object": "chat.completion",
                        "created": 1,
                        "model": "pixtral-12b-2409",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "one image"}, "finish_reason": "stop"}],
                        "usage": {"total_tokens": 8, "completion_tokens": 1, "prompt_tokens": 7},
                    }
                ).encode()
            )

    assert CvModel["Mistral"] is MistralCV and "Mistral OCR" not in CvModel
    with pytest.raises(ValueError, match="Mistral OCR"):
        MistralCV("fixture", "mistral-ocr-latest")
    with registered_provider(Provider, "mistral-vision") as url:
        mdl = MistralCV("fixture", lang=lang, base_url=url + "/edge/v1")
        try:
            with Image.new("RGB", (2, 2), "red") as img:
                answer, usage = mdl.describe(img)
            assert answer == "one image" and usage == 8 and len(calls) == 1
            path, authorized, body = calls[0]
            assert path == "/edge/v1/chat/completions" and authorized
            assert body["model"] == "pixtral-12b-2409"
            contents = body["messages"][0]["content"]
            assert any(row["type"] == "text" and prompt in row["text"] for row in contents)
            assert any(row["type"] == "image_url" and row["image_url"]["url"].startswith("data:image/") for row in contents)
        finally:
            mdl.client.close()
            await mdl.async_client.close()
