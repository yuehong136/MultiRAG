"""An actual gateway HTTP exchange for each translated image provider, including result downloads."""

import base64
import json
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from io import BytesIO
from typing import Any

import httpx
import pytest
from PIL import Image

from api.model_gateway.catalog import IMAGE_GENERATION, upstream_from_config
from api.model_gateway.limits import Limits
from common.image_providers import MODELS
from tests.unit.test_model_gateway_relay import AUTH, IMAGE_ID, IMAGES_URL, Gateway, _image_gateway

_EDITS = "/v1/images/edits"
_BODY = {"model": "image-default", "prompt": "a heron on a reed"}


def _png(mask: bool = False) -> bytes:
    image = Image.new("RGBA", (12, 8), (12, 23, 34, 255))
    if mask:
        image.putpixel((2, 1), (0, 0, 0, 0))
    buf = BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()


_PNG = _png()
_BYTES = base64.b64encode(_PNG).decode("ascii")
_BASE = ("reference.png", _PNG, "image/png")
_MASK = ("selection.png", _png(True), "image/png")


def _gateway(provider: str, handler: Callable[[httpx.Request], httpx.Response], **settings: Any) -> Gateway:
    gateway = _image_gateway(handler, **settings)
    target = upstream_from_config({"llm_factory": provider, "llm_name": MODELS[provider], "api_key": "provider-only"}, IMAGE_ID, IMAGE_GENERATION)
    gateway.store.models["image-default"] = replace(gateway.store.models["image-default"], price=None, upstream=target)
    return gateway


def _google(request: httpx.Request) -> httpx.Response:
    assert request.headers["x-goog-api-key"] == "provider-only" and "authorization" not in request.headers
    usage = {
        "promptTokenCount": 20,
        "candidatesTokenCount": 100,
        "thoughtsTokenCount": 10,
        "totalTokenCount": 130,
        "candidatesTokensDetails": [{"modality": "IMAGE", "tokenCount": 100}],
    }
    part = {"inlineData": {"data": _BYTES, "mimeType": "image/png"}}
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [part]}}], "usageMetadata": usage})


def test_google_generation_returns_openai_images_and_bills_image_and_reasoning_separately() -> None:
    gateway = _gateway("Gemini", _google)
    response = gateway.call("POST", IMAGES_URL, headers=AUTH, json={**_BODY, "size": "1024x1024", "n": 1, "response_format": "b64_json"})
    assert response.status_code == 200
    assert response.json()["data"] == [{"b64_json": _BYTES, "size": "12x8"}]
    assert gateway.upstream_json()["generationConfig"]["imageConfig"] == {"aspectRatio": "1:1", "imageSize": "1K"}
    entry = gateway.only_record()
    assert entry.usage.total_tokens == 130 and entry.usage.generated_images == 1
    assert entry.image_cost == entry.cost == Decimal("0.003105")
    assert _BYTES not in repr(entry) and _BODY["prompt"] not in repr(entry)


def test_google_extra_image_parts_cannot_expand_an_admitted_request_or_hide_usage() -> None:
    def multiple(request: httpx.Request) -> httpx.Response:
        result = _google(request).json()
        result["candidates"][0]["content"]["parts"].append({"inlineData": {"data": base64.b64encode(_MASK[1]).decode("ascii"), "mimeType": "image/png"}})
        return httpx.Response(200, json=result)

    gateway = _gateway("Gemini", multiple, frozen=True)
    gateway.store.caller = replace(gateway.store.caller, limits=Limits(ipm=1))
    response = gateway.call("POST", IMAGES_URL, headers=AUTH, json=_BODY)
    assert response.status_code == 200
    assert response.json()["data"] == [{"b64_json": _BYTES, "size": "12x8"}]
    assert response.json()["usage"]["generated_images"] == 2
    entry = gateway.only_record()
    assert entry.usage.total_tokens == 130 and entry.usage.generated_images == 2
    assert entry.image_cost == entry.cost == Decimal("0.003105")
    assert gateway.call("POST", IMAGES_URL, headers=AUTH, json=_BODY).status_code == 429
    assert len(gateway.upstream_requests) == 1


def test_edits_translate_display_alpha_to_a_binary_selection_without_inverting_the_area() -> None:
    gateway = _gateway("Gemini", _google)
    response = gateway.call("POST", _EDITS, headers=AUTH, data={**_BODY, "n": "1"}, files={"image[]": _BASE, "mask": _MASK})
    assert response.status_code == 200
    base, mask, prompt = gateway.upstream_json()["contents"][0]["parts"]
    assert base["imageMetadata"]["referenceType"] == "BASE_IMAGE" and prompt["text"] == _BODY["prompt"]
    assert mask["imageMetadata"]["referenceType"] == "MASK"
    with Image.open(BytesIO(base64.b64decode(mask["inlineData"]["data"]))) as selection:
        assert selection.size == (12, 8) and selection.getpixel((2, 1)) == 255 and selection.getpixel((0, 0)) == 0
    assert gateway.only_record().given == {"input_images": 1, "mask": True}


def test_wan_multipart_batch_preserves_order_and_never_sends_credentials_to_storage() -> None:
    def service(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.headers["authorization"] == "Bearer provider-only"
            body = json.loads(request.content)
            assert body["parameters"] == {"size": "1024*1024", "n": 2, "watermark": False}
            assert body["input"]["messages"][0]["content"][0]["image"].endswith(_BYTES)
            images = [{"image": f"https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/{i}.png?signature=private"} for i in (1, 2)]
            return httpx.Response(200, json={"output": {"choices": [{"message": {"content": images}}]}, "usage": {"image_count": 2}})
        assert "authorization" not in request.headers
        return httpx.Response(200, content=_PNG)

    gateway = _gateway("Tongyi-Qianwen", service)
    response = gateway.call("POST", _EDITS, headers=AUTH, data={**_BODY, "n": "2", "size": "1024x1024", "watermark": "false"}, files={"image": _BASE})
    assert response.status_code == 200 and len(response.json()["data"]) == 2
    assert [req.url.path for req in gateway.upstream_requests[1:]] == ["/1.png", "/2.png"]
    entry = gateway.only_record()
    assert entry.usage.generated_images == 2 and entry.image_cost is None
    assert "signature" not in response.text and "private" not in repr(entry)


def test_flux_polls_once_and_uses_final_credits_only() -> None:
    def service(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.headers["x-key"] == "provider-only"
            body = json.loads(request.content)
            assert (body["width"], body["height"]) == (1024, 1024)
            return httpx.Response(200, json={"id": "op-1", "polling_url": "https://api.eu.bfl.ai/v1/get_result?id=op-1", "cost": 99})
        if request.url.host == "api.eu.bfl.ai":
            assert request.headers["x-key"] == "provider-only"
            return httpx.Response(200, json={"id": "op-1", "status": "Ready", "cost": 4.2, "result": {"sample": "https://delivery.bfl.ai/file.png?sig=private"}})
        assert "x-key" not in request.headers and "authorization" not in request.headers
        return httpx.Response(200, content=_PNG)

    gateway = _gateway("BFL", service)
    response = gateway.call("POST", IMAGES_URL, headers=AUTH, json={**_BODY, "size": "1024x1024", "mode": "fast"})
    assert response.status_code == 200 and response.json()["data"][0]["b64_json"] == _BYTES
    assert len(gateway.upstream_requests) == 3
    assert gateway.only_record().image_cost == Decimal("0.042")


def test_settled_flux_charge_survives_an_interrupted_result_download() -> None:
    def service(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"id": "op-2", "polling_url": "https://api.bfl.ai/v1/get_result?id=op-2"})
        if request.url.host == "api.bfl.ai":
            return httpx.Response(200, json={"id": "op-2", "status": "Ready", "cost": 2.5, "result": {"sample": "https://delivery.bfl.ai/file.png"}})
        raise httpx.ReadTimeout("download timed out")

    gateway = _gateway("BFL", service)
    response = gateway.call("POST", IMAGES_URL, headers=AUTH, json=_BODY)
    assert response.status_code == 504
    assert len(gateway.upstream_requests) == 3
    entry = gateway.only_record()
    assert entry.failed and entry.cost == entry.image_cost == Decimal("0.025")
    assert entry.usage.generated_images == 1


@pytest.mark.parametrize("options", [{"stream": True}, {"n": 2}, {"timeout": 10}, {"key": "escape"}, {"response_format": "url"}, {"image": "https://example.com"}, {"size": "400x200"}])
def test_reject_unsupported_fields_before_a_paid_call(options: dict[str, Any]) -> None:
    gateway = _gateway("Gemini", _google)
    response = gateway.call("POST", IMAGES_URL, headers=AUTH, json={**_BODY, **options})
    assert response.status_code == 400 and not gateway.upstream_requests


@pytest.mark.parametrize("provider, files", [("Tongyi-Qianwen", {"image": _BASE, "mask": _MASK}), ("Gemini", {"mask": _MASK}), ("BFL", {"image": _BASE, "mask": _BASE})])
def test_invalid_masks_fail_locally(provider: str, files: dict[str, Any]) -> None:
    gateway = _gateway(provider, _google)
    response = gateway.call("POST", _EDITS, headers=AUTH, data=_BODY, files=files)
    assert response.status_code == 400 and not gateway.upstream_requests


def test_native_provider_failure_never_replays_a_paid_call_or_discloses_the_response() -> None:
    gateway = _gateway("BFL", lambda request: httpx.Response(500, json={"error": "private"}), num_retries=2)
    model = gateway.store.models["image-default"]
    gateway.store.models["image-default"] = [model, replace(model, model_id="d" * 32, upstream=replace(model.upstream, model_id="d" * 32))]
    response = gateway.call("POST", IMAGES_URL, headers=AUTH, json=_BODY)
    assert response.status_code == 502 and response.headers["x-should-retry"] == "false"
    assert len(gateway.upstream_requests) == 1 and "private" not in response.text


def test_kling_edit_polls_same_task_and_downloads_without_api_key() -> None:
    buf = BytesIO()
    Image.new("RGB", (300, 500)).save(buf, "PNG")
    url = "https://p1-kling.kechuangai.com/image.png?sig=private"
    task = {"id": "drawing", "status": "submitted"}

    def service(request: httpx.Request) -> httpx.Response:
        if str(request.url) == url:
            assert "authorization" not in request.headers
            return httpx.Response(200, content=_PNG)
        assert request.headers["authorization"] == "Bearer provider-only"
        if request.method == "POST":
            assert str(request.url) == "https://api-beijing.klingai.com/image-generation/kling-4.0"
            assert json.loads(request.content) == {
                "contents": [{"type": "prompt", "text": _BODY["prompt"]}, {"type": "refer_image", "id": "image_1", "url": base64.b64encode(buf.getvalue()).decode()}],
                "settings": {"resolution": "4k", "result_type": "single", "n": 1},
            }
            return httpx.Response(200, json={"code": 0, "data": task})
        assert str(request.url) == "https://api-beijing.klingai.com/tasks?task_ids=drawing"
        return httpx.Response(200, json={"code": 0, "data": [{**task, "status": "succeeded", "outputs": [{"type": "image", "url": url}]}]})

    gateway = _gateway("Kling", service)
    response = gateway.call("POST", _EDITS, headers=AUTH, data={**_BODY, "resolution": "4k"}, files={"image": ("input.png", buf.getvalue(), "image/png")})
    assert response.status_code == 200, response.text
    assert response.json()["data"] == [{"b64_json": _BYTES, "size": "12x8"}]
    assert "private" not in response.text and len(gateway.upstream_requests) == 3
    assert gateway.only_record().usage.generated_images == 1


def test_kling_quota_errors_are_terminal_and_do_not_forward_provider_response() -> None:
    gateway = _gateway("Kling", lambda _: httpx.Response(429, json={"code": 1102, "message": "private"}))
    response = gateway.call("POST", IMAGES_URL, headers=AUTH, json=_BODY)
    assert response.status_code == 429 and response.json()["error"]["code"] == "insufficient_quota"
    assert "private" not in response.text and len(gateway.upstream_requests) == 1
