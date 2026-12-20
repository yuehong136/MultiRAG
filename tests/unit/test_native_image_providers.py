"""Native image contracts exercised through HTTPX without provider credentials or billable requests."""

import base64
import json
from collections.abc import AsyncIterator, Callable
from io import BytesIO
from typing import Any

import httpx
import pytest
from PIL import Image

from api.db.provider_catalog import provider_transport
from api.db.services import model_provider_service
from common import settings
from common.app_config import get_factory_llm_infos
from common.image_providers import (
    MASK_ENCODINGS,
    MAX_REFERENCES,
    MODELS,
    PARAMETERS,
    ImageProviderError,
    ImageRefusedError,
    ImageRequestError,
    InputImage,
    endpoint,
    fetch_flux,
    generate,
    submit_flux,
    transport,
)
from core.llm import ImageGenerationModel

WAN = "Tongyi-Qianwen"
POLL = "https://api.eu2.bfl.ai/v1/get_result?id=job-1"
SAMPLE = "https://delivery-eu1.bfl.ai/results/image.png?sig=private"
WAN_SAMPLE = "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/generated.png?Expires=123&Signature=private"


def _png(mode: str, color: int | str) -> bytes:
    buf = BytesIO()
    Image.new(mode, (512, 512), color).save(buf, format="PNG")
    return buf.getvalue()


PNG = _png("RGB", "green")
MASK = _png("L", 255)
REF = InputImage(PNG, "image/png")
SELECTION = ("mask.png", MASK, "image/png")
INLINE = base64.b64encode(PNG).decode("ascii")


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    # Even a client with unsafe defaults must never forward them to a signed download.
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True, headers={"Authorization": "Bearer default", "x-key": "default", "Cookie": "private=true"})


@pytest.mark.parametrize("provider", list(MODELS))
def test_configured_models_and_parameter_capabilities(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    factory = next(item for item in get_factory_llm_infos() if item["name"] == provider)
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [factory])
    declared = [row for row in model_provider_service.catalog(provider) if "image_generation" in row.model_types]
    assert [(row.model_name, row.model_types, row.max_tokens, row.is_tools) for row in declared] == [(MODELS[provider], ["image_generation"], 0, False)]
    assert "IMAGE GENERATION" in factory["tags"]
    driver = ImageGenerationModel[provider]
    assert driver.PARAMETERS == PARAMETERS[provider]
    assert driver.PROBE_PARAMS.keys() <= driver.PARAMETERS.keys()
    assert driver.MASK_ENCODING == MASK_ENCODINGS[provider]
    assert driver.MAX_REFERENCES == MAX_REFERENCES[provider]


@pytest.mark.parametrize("region,host", [("cn", "dashscope.aliyuncs.com"), ("intl", "dashscope-intl.aliyuncs.com")])
def test_tongyi_preserves_region_and_custom_root(region: str, host: str) -> None:
    base = provider_transport(WAN, "key", "", region)[1]
    path = "/api/v1/services/aigc/multimodal-generation/generation"
    assert endpoint(WAN, base) == f"https://{host}{path}"
    workspace = "https://workspace.ap-southeast-1.maas.aliyuncs.com"
    assert endpoint(WAN, workspace + "/compatible-mode/v1/") == workspace + path
    assert endpoint(WAN, workspace + path) == workspace + path


@pytest.mark.parametrize("provider", list(MODELS))
async def test_driver_uses_a_single_generation(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    sent = []

    def handle(request: httpx.Request) -> httpx.Response:
        if provider == "Kling":
            if request.method == "POST":
                sent.append(json.loads(request.content))
                return httpx.Response(200, json={"code": 0, "data": {"id": "i1", "status": "submitted"}})
            if request.url.path == "/tasks":
                assert request.url.params["task_ids"] == "i1"
                return httpx.Response(200, json={"code": 0, "data": [{"id": "i1", "status": "succeeded", "outputs": [{"type": "image", "url": "https://p1-kling.klingai.com/img"}]}]})
            assert "authorization" not in request.headers
            return httpx.Response(200, content=PNG)
        if request.method == "GET":
            if request.url.host == "api.eu2.bfl.ai":
                return httpx.Response(200, json={"id": "job-1", "status": "Ready", "result": {"sample": SAMPLE}})
            return httpx.Response(200, content=PNG)
        sent.append(json.loads(request.content))
        if provider == "BFL":
            return httpx.Response(200, json={"id": "job-1", "polling_url": POLL})
        if provider == "Gemini":
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"inlineData": {"data": INLINE}}]}}]})
        return httpx.Response(200, json={"output": {"choices": [{"message": {"content": [{"image": WAN_SAMPLE}]}}]}})

    async with _client(handle) as client:
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)
        driver = ImageGenerationModel[provider]("synthetic", MODELS[provider])
        result = await driver.async_generate("lake", **driver.PROBE_PARAMS)
    assert len(sent) == 1 and [image.data for image in result.images] == [PNG]
    if provider == "Kling":
        assert sent == [{"contents": [{"type": "prompt", "text": "lake"}], "settings": {"result_type": "single", "resolution": "2k", "n": 1}}]
    elif provider == "BFL":
        assert sent == [{"prompt": "lake", "mode": "fast", "resolution": "1MP"}]
    elif provider == "Gemini":
        assert sent[0]["contents"] == [{"role": "user", "parts": [{"text": "lake"}]}]
    else:
        assert sent[0]["input"] == {"messages": [{"role": "user", "content": [{"text": "lake"}]}]}


async def test_wan_reference_edit_and_billing_by_successful_outputs() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.headers["authorization"] == "Bearer test-key"
            assert json.loads(request.content) == {
                "model": "wan2.7-image-pro",
                "input": {"messages": [{"role": "user", "content": [{"image": f"data:image/png;base64,{INLINE}"}, {"text": "edit"}]}]},
                "parameters": {"n": 2, "size": "1280*720", "seed": 0, "watermark": True},
            }
            # Shape from DashScope's synchronous multi-modal generation example, one successful output.
            return httpx.Response(
                200,
                json={
                    "output": {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": [{"type": "image", "image": WAN_SAMPLE}]}}], "finished": True},
                    "usage": {"image_count": 1, "size": "512*512", "input_tokens": 10867, "output_tokens": 2, "total_tokens": 10869},
                },
            )
        assert str(request.url) == WAN_SAMPLE
        assert not ({"authorization", "x-key", "cookie"} & request.headers.keys())
        return httpx.Response(200, content=PNG)

    async with _client(handle) as client:
        result = await generate(client, WAN, "test-key", MODELS[WAN], None, "edit", [REF], n=2, size="1280*720", seed=0, watermark=True)
    assert result.usage == {"generated_images": 1, "input_images": 1, "image_count": 1, "input_tokens": 10867, "output_tokens": 2, "total_tokens": 10869}
    assert result.images[0].details == {"size": "512x512"}
    assert "private" not in repr(result)


async def test_gemini_binary_mask_references_and_modality_usage() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://generativelanguage.googleapis.com/v1beta/models/gemini-nano-banana-3:generateContent"
        assert request.headers["x-goog-api-key"] == "test-key" and "authorization" not in request.headers
        asked = json.loads(request.content)
        assert asked["generationConfig"] == {"responseModalities": ["IMAGE"], "imageConfig": {"background": "TRANSPARENT", "imageSize": "1K", "aspectRatio": "1:1"}}
        base, reference, mask, text = asked["contents"][0]["parts"]
        assert base["imageMetadata"] == {"referenceType": "BASE_IMAGE"}
        assert mask["imageMetadata"] == {"referenceType": "MASK"}
        assert reference == {"inlineData": {"mimeType": "image/png", "data": INLINE}}
        assert base64.b64decode(mask["inlineData"]["data"]) == MASK
        assert text == {"text": "paint"}
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"finishReason": "STOP", "content": {"parts": [{"thought": True, "inlineData": {"data": "skip"}}, {"text": "skip"}, {"inlineData": {"data": INLINE, "mimeType": "image/png"}}]}}
                ],
                "usageMetadata": {
                    "promptTokenCount": 15,
                    "candidatesTokenCount": 1120,
                    "thoughtsTokenCount": 7,
                    "totalTokenCount": 1142,
                    "promptTokensDetails": [{"modality": "TEXT", "tokenCount": 3}, {"modality": "IMAGE", "tokenCount": 12}],
                    "candidatesTokensDetails": [{"modality": "IMAGE", "tokenCount": 1120}],
                },
            },
        )

    async with _client(handle) as client:
        result = await generate(client, "Gemini", "test-key", MODELS["Gemini"], None, "paint", [REF, REF], mask=SELECTION, background="transparent", image_size="1K", aspect_ratio="1:1")
    assert [img.data for img in result.images] == [PNG]
    assert result.usage == {
        "input_tokens": 15,
        "output_tokens": 1127,
        "total_tokens": 1142,
        "input_tokens_details": {"text_tokens": 3, "image_tokens": 12},
        "output_tokens_details": {"image_tokens": 1120, "reasoning_tokens": 7},
    }


async def test_flux_submit_only_once_poll_in_original_region_and_settle() -> None:
    polls = iter(["Pending", "Reasoning", "Generating", "Ready"])
    submitted = []
    gray = _png("L", 127)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert str(request.url) == "https://api.eu.bfl.ai/v1/flux-3.1-image"
            assert request.headers["x-key"] == "test-key"
            submitted.append(json.loads(request.content))
            return httpx.Response(200, json={"id": "job-1", "polling_url": POLL, "cost": 1})
        if str(request.url) == POLL:
            assert request.headers["x-key"] == "test-key"
            return httpx.Response(200, json={"id": "job-1", "status": next(polls), "result": {"sample": SAMPLE}, "cost": 1.5})
        assert str(request.url) == SAMPLE
        assert not ({"x-key", "authorization", "cookie"} & request.headers.keys())
        return httpx.Response(200, content=PNG)

    async with _client(handle) as client:
        url = await submit_flux(client, "test-key", "https://api.eu.bfl.ai/v1", "edit", [REF], mask=("mask.png", gray, "image/png"), width=1024, height=768)
        for _ in range(3):
            assert await fetch_flux(client, "test-key", url) is None
        result = await fetch_flux(client, "test-key", url)
    assert result is not None and result.images[0].data == PNG and result.usage == {"generated_images": 1, "cost": 1.5}
    assert submitted == [
        {"prompt": "edit", "images": ["data:image/png;base64," + INLINE], "mask": "data:image/png;base64," + base64.b64encode(gray).decode(), "output_format": "png", "width": 1024, "height": 768}
    ]
    assert "private" not in repr(result)


@pytest.mark.parametrize(
    "provider,params,count",
    [
        ("BFL", {"webhook_url": "https://example.org"}, 0),
        ("BFL", {"mask": SELECTION}, 10),
        ("BFL", {"width": 220}, 0),
        ("BFL", {"width": 512, "height": 8192}, 0),
        ("BFL", {"aspect_ratio": "match_first_image"}, 0),
        ("BFL", {"resolution": "4k", "width": 512, "height": 512}, 0),
        ("Gemini", {"mask": SELECTION}, 0),
        ("Gemini", {"n": 2}, 0),
        ("Gemini", {"image_size": "512"}, 0),
        ("Gemini", {}, 15),
        (WAN, {"n": 5}, 0),
        (WAN, {"n": True}, 0),
        (WAN, {"size": "4K"}, 1),
        (WAN, {"size": "1280*121"}, 0),
        (WAN, {"seed": -1}, 0),
        (WAN, {"mask": SELECTION}, 1),
        (WAN, {}, 10),
    ],
)
async def test_invalid_settings_rejected_before_submission(provider: str, params: dict[str, Any], count: int) -> None:
    async with _client(lambda request: pytest.fail("billable request")) as client:
        with pytest.raises(ImageRequestError):
            await generate(client, provider, "key", MODELS[provider], None, "test", [REF] * count, **params)


@pytest.mark.parametrize(
    "provider,status,payload,stage",
    [
        (WAN, 400, {"code": "DataInspectionFailed", "message": "private"}, None),
        ("Gemini", 200, {"promptFeedback": {"blockReason": "SAFETY"}}, "input"),
        ("Gemini", 200, {"candidates": [{"finishReason": "IMAGE_SAFETY"}]}, "output"),
        ("BFL", 200, {"id": "job-1", "status": "Content Moderated"}, "output"),
    ],
)
async def test_refusals_are_terminal_and_redacted(provider: str, status: int, payload: dict[str, Any], stage: str | None) -> None:
    async with _client(lambda request: httpx.Response(status, json=payload)) as client:
        with pytest.raises(ImageRefusedError) as error:
            if provider == "BFL":
                await fetch_flux(client, "key", POLL)
            else:
                await generate(client, provider, "key", MODELS[provider], None, "test")
    assert error.value.stage == stage and "private" not in str(error.value)


@pytest.mark.parametrize(
    "url",
    ["http://api.bfl.ai", "https://api.bfl.ai.evil.invalid", "https://delivery-eu1.bfl.ai", "https://api.bfl.ai@localhost", "https://api.bfl.ai:8443", "https://user@api.bfl.ai", "https://127.0.0.1"],
)
async def test_poll_auth_never_sent_to_untrusted_destinations(url: str) -> None:
    async with _client(lambda request: pytest.fail("credential disclosure")) as client:
        with pytest.raises(ImageProviderError):
            await fetch_flux(client, "test-key", url + "/v1/get_result?id=job-1")


@pytest.mark.parametrize("url", ["https://127.0.0.1/private", "https://api.bfl.ai/private", "https://delivery-eu1.bfl.ai.attacker.test/private", WAN_SAMPLE])
async def test_download_requires_an_independent_delivery_host(url: str) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == POLL
        return httpx.Response(200, json={"id": "job-1", "status": "Ready", "result": {"sample": url}})

    async with _client(handle) as client:
        with pytest.raises(ImageProviderError) as exc:
            await fetch_flux(client, "test-key", POLL)
    assert "private" not in str(exc.value)


@pytest.mark.parametrize("failure", ["redirect", "content-length", "stream", "html", "timeout", "mismatch", "error"])
async def test_flux_failures_do_not_expose_links_or_resubmit(failure: str) -> None:
    posts = []
    settlements: list[dict[str, Any]] = []

    async def settled(usage: dict[str, Any]) -> None:
        settlements.append(usage)

    async def chunks() -> AsyncIterator[bytes]:
        yield PNG
        yield b"x" * 3

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.method)
            return httpx.Response(200, json={"id": "job-1", "polling_url": POLL})
        if str(request.url) == POLL:
            if failure == "mismatch":
                return httpx.Response(200, json={"id": "wrong", "status": "Ready", "result": {"sample": SAMPLE}})
            if failure == "error":
                return httpx.Response(429, json={"message": SAMPLE})
            return httpx.Response(200, json={"id": "job-1", "status": "Ready", "result": {"sample": SAMPLE}})
        assert str(request.url) == SAMPLE and failure not in ("mismatch", "error")
        if failure == "timeout":
            raise httpx.ReadTimeout("private")
        if failure == "redirect":
            return httpx.Response(302, headers={"Location": "https://other.example"})
        if failure == "content-length":
            return httpx.Response(200, content=PNG, headers={"Content-Length": str(transport.MAX_RESULT_BYTES + 1)})
        if failure == "stream":
            return httpx.Response(200, content=chunks())
        return httpx.Response(200, content=b"<html>not an image</html>")

    async with _client(handle) as client:
        with pytest.raises(ImageProviderError) as exc:
            if failure == "stream":
                await transport.download(client, "BFL", SAMPLE, len(PNG) + 1)
            else:
                await generate(client, "BFL", "test-key", MODELS["BFL"], None, "test", on_flux_settled=settled)
    assert settlements == ([] if failure in ("mismatch", "error", "stream") else [{"generated_images": 1}])
    assert len(posts) == int(failure != "stream")
    assert exc.value.status_code == {"timeout": 504, "error": 429}.get(failure, 502)
    assert "private" not in str(exc.value)


async def test_pending_flux_job_times_out_without_a_second_submission() -> None:
    sent = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request.method)
        if request.method == "POST":
            return httpx.Response(200, json={"id": "job-1", "polling_url": POLL})
        return httpx.Response(200, json={"id": "job-1", "status": "Pending"})

    async with _client(handle) as client:
        with pytest.raises(ImageProviderError) as exc:
            await generate(client, "BFL", "test-key", MODELS["BFL"], None, "test", timeout=0.05)
    assert exc.value.status_code == 504 and sent == ["POST", "GET"]


@pytest.mark.parametrize(
    "url",
    [
        "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/x.png?Signature=private",
        "https://dashscope-result-wlcb-acdr-1.oss-cn-wulanchabu-acdr-1.aliyuncs.com/example.png",
        "https://dashscope-result-hz.oss-cn-hangzhou.aliyuncs.com/example.png",
        "https://dashscope-result-sh.oss-accelerate.aliyuncs.com/example.png",
        "https://dashscope-result-sg.oss-ap-southeast-1.aliyuncs.com/example.png",
    ],
)
async def test_wan_result_hosts_are_distinct_from_workspace_addresses(url: str) -> None:
    async with _client(lambda request: httpx.Response(200, content=PNG)) as client:
        assert (await transport.download(client, WAN, url)).data == PNG


@pytest.mark.parametrize(
    "url",
    [
        "https://dashscope-result-bj.oss-cn-shanghai.aliyuncs.com/x.png",
        "https://unrelated-bucket.oss-cn-beijing.aliyuncs.com/x.png",
        "https://dashscope-result-hz.oss-cn-hangzhou.aliyuncs.com.evil.example/x.png",
        "https://dashscope-result-sh.oss-accelerate.aliyuncs.com:8443/x.png",
        SAMPLE,
    ],
)
async def test_wan_rejects_unrelated_storage(url: str) -> None:
    async with _client(lambda request: pytest.fail("untrusted download")) as client:
        with pytest.raises(ImageProviderError):
            await transport.download(client, WAN, url)


@pytest.mark.parametrize("provider", list(MODELS))
async def test_wrong_model_does_not_route_to_another_generation(provider: str) -> None:
    async with _client(lambda request: pytest.fail("model substitution")) as client:
        with pytest.raises(ImageRequestError):
            await generate(client, provider, "test-key", "unknown", None, "test")


@pytest.mark.parametrize("url", [POLL.replace("get_result", "credits"), POLL + "&id=job-2", POLL.replace("eu2", "test")])
async def test_reject_invalid_regional_poll_url_before_using_credentials(url: str) -> None:
    async with _client(lambda request: pytest.fail("credential disclosure")) as client:
        with pytest.raises(ImageProviderError):
            await fetch_flux(client, "test-key", url)


async def test_malformed_provider_output_is_not_a_success() -> None:
    async with _client(lambda request: httpx.Response(200, json={"candidates": [{"content": {"parts": [{"inlineData": {"data": "not-valid-base64"}}]}}]})) as client:
        with pytest.raises(ImageProviderError):
            await generate(client, "Gemini", "test-key", MODELS["Gemini"], None, "test")


@pytest.mark.parametrize("status", [400, 401, 429])
async def test_kling_poll_failure_does_not_turn_an_accepted_job_into_a_rejected_submission(status: int) -> None:
    methods = []

    def service(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "POST":
            return httpx.Response(200, json={"code": 0, "data": {"id": "art", "status": "submitted"}})
        return httpx.Response(status, json={"code": 1102, "message": "private"})

    async with _client(service) as client:
        with pytest.raises(ImageProviderError) as exc:
            await generate(client, "Kling", "test-key", MODELS["Kling"], None, "lake")
        assert exc.value.status_code == 502
    assert methods == ["POST", "GET"]
