"""Offline checks of the paid-job gates and the actual SDK over an in-process transport."""

import base64
import json
import logging
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from openai import AsyncOpenAI
from PIL import Image

from core.llm import image_generation
from tests.manual import image_generation_canary as canary

ENV = {
    "IMAGE_CANARY_ENABLED": "1",
    "IMAGE_CANARY_PROVIDER_ENABLED": "1",
    "IMAGE_CANARY_BRANCH": "main",
    "IMAGE_CANARY_PROVIDER": "OpenAI",
    "IMAGE_CANARY_KEY": "test-only-credential",
    "GITHUB_ACTIONS": "true",
    "GITHUB_EVENT_NAME": "schedule",
    "GITHUB_REF_PROTECTED": "true",
    "GITHUB_REF": "refs/heads/main",
}


def test_secrets_only_reach_the_protected_opt_in_step() -> None:
    workflow = Path(__file__).resolve().parents[2] / ".github/workflows/image-canary.yml"
    document = yaml.load(workflow.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert set(document["on"]) == {"schedule", "workflow_dispatch"}
    assert document["permissions"] == {"contents": "read"}
    job = document["jobs"]["generate"]
    assert "vars.IMAGE_CANARY_ENABLED == '1'" in job["if"]
    assert "github.event.repository.fork == false" in job["if"]
    assert "github.ref_protected" in job["if"]
    assert "github.event.repository.default_branch" in job["if"]
    matrix = job["strategy"]["matrix"]["include"]
    ids = {"OpenAI": "openai", "VolcEngine": "ark", "Gemini": "gemini", "BFL": "bfl", "Tongyi-Qianwen": "wan"}
    assert len(matrix) == len(ids)
    assert {row["provider"] for row in matrix} == set(canary.MODELS) == set(ids)
    assert job["environment"] == "${{ matrix.environment }}"
    for row in matrix:
        name = ids[row["provider"]]
        assert row["environment"] == f"image-canary-{name}"
        assert row["opt_in"] == f"IMAGE_CANARY_{name.upper()}_ENABLED"
        assert row["credential"] == f"IMAGE_CANARY_{name.upper()}_KEY"
    assert all(step["if"] == "vars[matrix.opt_in] == '1'" for step in job["steps"])
    assert "secrets" not in str(job["steps"][:-1])
    assert job["steps"][-1]["env"]["IMAGE_CANARY_PROVIDER_ENABLED"] == "${{ vars[matrix.opt_in] }}"
    assert job["steps"][-1]["env"]["IMAGE_CANARY_KEY"] == "${{ secrets[matrix.credential] }}"


@pytest.mark.parametrize(
    "override",
    [
        {"IMAGE_CANARY_ENABLED": ""},
        {"IMAGE_CANARY_PROVIDER_ENABLED": ""},
        {"IMAGE_CANARY_PROVIDER_ENABLED": "0", "IMAGE_CANARY_PROVIDER": "BFL"},
        {"GITHUB_ACTIONS": "false"},
        {"GITHUB_EVENT_NAME": "pull_request"},
        {"GITHUB_REF_PROTECTED": "false"},
        {"GITHUB_REF": "refs/heads/test"},
        {"IMAGE_CANARY_BRANCH": ""},
        {"IMAGE_CANARY_PROVIDER": "other"},
        {"IMAGE_CANARY_KEY": ""},
    ],
)
async def test_invalid_configuration_never_opens_a_client(monkeypatch: pytest.MonkeyPatch, override: dict[str, str]) -> None:
    monkeypatch.setattr(image_generation, "AsyncOpenAI", lambda **kwargs: pytest.fail("unexpected client"))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: pytest.fail("unexpected native client"))
    assert await canary.main({**ENV, **override}) == 2


def _transport(monkeypatch: pytest.MonkeyPatch, response: httpx.Response) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        logging.warning("server returned private-content")
        return response

    def client(**options: Any) -> AsyncOpenAI:
        return AsyncOpenAI(**options, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    monkeypatch.setattr(image_generation, "AsyncOpenAI", client)
    return requests


def _answer(*, count: int = 1, usage: bool = True, corrupt: bool = False, size: int = 1024) -> httpx.Response:
    buffer = BytesIO()
    Image.new("RGB", (size, size)).save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()[:32] if corrupt else buffer.getvalue()).decode()
    body: dict[str, Any] = {"created": 1, "data": [{"b64_json": encoded}] * count}
    if usage:
        body["usage"] = {"total_tokens": 100, "output_tokens": 95, "input_tokens": 5, "generated_images": count}
    return httpx.Response(200, json=body)


@pytest.mark.parametrize(("provider", "url"), [("OpenAI", "https://api.openai.com/v1/images/generations"), ("VolcEngine", "https://ark.cn-beijing.volces.com/api/v3/images/generations")])
async def test_one_paid_request(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], provider: str, url: str) -> None:
    requests = _transport(monkeypatch, _answer())
    assert await canary.main({**ENV, "IMAGE_CANARY_PROVIDER": provider}) == 0
    (request,) = requests
    assert str(request.url) == url
    body = json.loads(request.content)
    assert body.pop("model") == canary.MODELS[provider]
    assert body.pop("prompt")
    assert body == ({"size": "1024x1024", "quality": "low", "n": 1} if provider == "OpenAI" else {"size": "1K", "response_format": "b64_json"})
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "ok"
    assert report["total_tokens"] == 100
    assert report["width"] == report["height"] == 1024


@pytest.mark.parametrize("case", ["rate_limit", "usage_missing", "extra_image", "corrupt_image", "wrong_dimensions", "ark_count_mismatch"])
async def test_failure_is_sanitized_and_not_retried(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture, case: str) -> None:
    provider = "VolcEngine" if case == "ark_count_mismatch" else "OpenAI"
    if case == "rate_limit":
        answer = httpx.Response(429, json={"error": {"message": "private-content " + ENV["IMAGE_CANARY_KEY"]}})
    elif case == "ark_count_mismatch":
        payload = _answer().json()
        payload["usage"]["generated_images"] = 3
        answer = httpx.Response(200, json=payload)
    else:
        answer = _answer(count=2 if case == "extra_image" else 1, usage=case != "usage_missing", corrupt=case == "corrupt_image", size=32 if case == "wrong_dimensions" else 1024)
    requests = _transport(monkeypatch, answer)
    assert await canary.main({**ENV, "GITHUB_EVENT_NAME": "workflow_dispatch", "IMAGE_CANARY_PROVIDER": provider}) == 1
    assert len(requests) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["status"] == ("http_429" if case == "rate_limit" else "invalid_response")
    logs = captured.out + captured.err + caplog.text
    for sensitive in ("private-content", ENV["IMAGE_CANARY_KEY"], "b64_json", "blue square"):
        assert sensitive not in logs


NATIVE = {
    "Gemini": "https://generativelanguage.googleapis.com/v1beta/models/gemini-nano-banana-3:generateContent",
    "BFL": "https://api.bfl.ai/v1/flux-3.1-image",
    "Tongyi-Qianwen": "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
}


@pytest.mark.parametrize("provider", NATIVE)
@pytest.mark.parametrize("case", ["success", "missing_usage", "rate_limit"])
async def test_native_generation_and_settlement(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture, provider: str, case: str) -> None:
    poll = "https://api.eu2.bfl.ai/v1/get_result?id=private-job"
    sample = "https://delivery-eu1.bfl.ai/image.png?sig=private-content" if provider == "BFL" else "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/image.png?Signature=private-content"
    encoded = _answer().json()["data"][0]["b64_json"]
    requests: list[httpx.Request] = []
    usage = case == "success"

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if case == "rate_limit":
            return httpx.Response(429, json={"error": {"message": "private-content " + ENV["IMAGE_CANARY_KEY"]}})
        if request.method == "POST":
            if provider == "Gemini":
                payload = {"candidates": [{"content": {"parts": [{"inlineData": {"data": encoded}}]}}], "usageMetadata": {"totalTokenCount": 1142} if usage else {}}
            elif provider == "BFL":
                payload = {"id": "private-job", "polling_url": poll, "cost": 9}
            else:
                payload = {"output": {"choices": [{"message": {"content": [{"image": sample}]}}]}, "usage": {"image_count": 1} if usage else {}}
            return httpx.Response(200, json=payload)
        if str(request.url) == poll:
            return httpx.Response(200, json={"id": "private-job", "status": "Ready", "result": {"sample": sample}, "cost": 1.5 if usage else None})
        return httpx.Response(200, content=base64.b64decode(encoded))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)
    code = await canary.main({**ENV, "IMAGE_CANARY_PROVIDER": provider})
    assert code == (0 if case == "success" else 1)
    assert client.is_closed
    expected = [("POST", NATIVE[provider])]
    if case != "rate_limit" and provider != "Gemini":
        if provider == "BFL":
            expected.append(("GET", poll))
        expected.append(("GET", sample))
        assert not ({"authorization", "x-key", "x-goog-api-key"} & requests[-1].headers.keys())
    assert [(r.method, str(r.url)) for r in requests] == expected
    body = json.loads(requests[0].content)
    if provider == "BFL":
        assert body.pop("prompt")
        assert body == {"mode": "fast", "resolution": "1MP"}
    elif provider == "Gemini":
        assert body["generationConfig"] == {"responseModalities": ["IMAGE"], "imageConfig": {"imageSize": "1K"}}
    else:
        assert body["model"] == "wan2.7-image-pro"
        assert body["parameters"] == {"n": 1, "size": "1K"}
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["status"] == {"success": "ok", "missing_usage": "invalid_response", "rate_limit": "provider_429"}[case]
    if case == "success":
        unit, value = {"BFL": ("credits", 1.5), "Gemini": ("total_tokens", 1142), "Tongyi-Qianwen": ("image_count", 1)}[provider]
        assert report[unit] == value
        assert set(report) == {"provider", "model", "width", "height", "elapsed_ms", "status", unit}
    for sensitive in (ENV["IMAGE_CANARY_KEY"], "private-content", "private-job", "blue square", encoded[:30]):
        assert sensitive not in captured.out + captured.err + caplog.text
