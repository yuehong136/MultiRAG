"""Exercise the actual OpenAI v3 wire contract, including the structured browser actions."""

import base64
import json
from typing import Any

import httpx2
import pytest
from openai import APITimeoutError, AsyncOpenAI

from agent.browser_runtime import BrowserModel, Finish
from core.llm import new_api
from core.llm.image_generation import InputImage, OpenAIImage, VolcEngineImage

_ACTIONS = {"Finish", "Browse", "Navigate", "Interact", "Upload", "Fill", "Press", "SwitchTab"}


def response_payload(model: str) -> dict[str, Any]:
    call = {"id": "fc_1", "call_id": "call_1", "type": "function_call", "status": "completed", "name": "Finish", "arguments": '{"success":true,"text":"OK"}'}
    return {"id": "resp_1", "model": model, "object": "response", "created_at": 1, "status": "completed", "output": [{"type": "reasoning", "id": "rs_1", "summary": []}, call]}


@pytest.mark.parametrize("model_name,send_temperature", [("gpt-4.1", True), ("gpt-5.4", False), ("gpt-6-astra", False)])
async def test_openai_browser_uses_stateless_responses_with_real_sdk(model_name: str, send_temperature: bool) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        assert body["model"] == model_name
        assert body["store"] is False and "previous_response_id" not in body
        assert body["instructions"] and json.loads(body["input"][-1]["content"]) == {"step": 1}
        assert ("temperature" in body) is send_temperature
        if send_temperature:
            assert body["temperature"] == 0
        assert body["tool_choice"] == "required" and not body["parallel_tool_calls"]
        assert all(tool["strict"] and tool["type"] == "function" and tool["parameters"]["additionalProperties"] is False for tool in body["tools"])
        assert {tool["name"] for tool in body["tools"]} == _ACTIONS
        return httpx2.Response(200, json=response_payload(model_name))

    model = BrowserModel(model_name, "owned-test", "https://fixture.invalid/v1", 0, 0, "responses")
    async with AsyncOpenAI(api_key=model.api_key, base_url=model.base_url, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))) as client:
        assert await model.choose(client, "test", {"step": 1}) == Finish(success=True, text="OK")
    assert client.is_closed()


@pytest.mark.parametrize("case", ["endpoint-rejected", "partial-response", "partial-action", "no-action", "two-actions", "unknown-action", "invalid-arguments"])
async def test_failed_browser_response_never_switches_protocol_or_executes_partial_action(case: str) -> None:
    paths: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        paths.append(request.url.path)
        if case == "endpoint-rejected":
            return httpx2.Response(400, json={"error": {"message": "private-provider-text"}})
        payload = response_payload("gpt-6-astra")
        call = payload["output"][-1]
        if case == "partial-response":
            payload["status"] = "incomplete"
        elif case == "partial-action":
            call["status"] = "in_progress"
        elif case == "no-action":
            payload["output"].pop()
        elif case == "two-actions":
            payload["output"].append(call)
        elif case == "unknown-action":
            call["name"] = "Unregistered"
        elif case == "invalid-arguments":
            call["arguments"] = '{"success":true,"text":"private-provider-text","extra":"denied"}'
        return httpx2.Response(200, json=payload)

    model = BrowserModel("gpt-6-astra", "owned-test", "https://fixture.invalid/v1", 0, 0, "responses")
    async with AsyncOpenAI(api_key=model.api_key, base_url=model.base_url, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))) as client:
        with pytest.raises(RuntimeError) as error:
            await model.choose(client, "test", {})
    assert paths == ["/v1/responses"]
    assert "private-provider-text" not in str(error.value)


async def test_other_provider_uses_strict_chat_tools_with_real_sdk() -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        assert body["tool_choice"] == "required" and not body["parallel_tool_calls"]
        assert body["temperature"] == 0
        assert all(tool["function"]["strict"] for tool in body["tools"])
        assert {tool["function"]["name"] for tool in body["tools"]} == _ACTIONS
        call = {"id": "call_1", "type": "function", "function": {"name": "Finish", "arguments": '{"success":true,"text":"OK"}'}}
        return httpx2.Response(
            200,
            json={
                "id": "test",
                "model": "controlled",
                "object": "chat.completion",
                "created": 1,
                "choices": [{"index": 0, "message": {"role": "assistant", "tool_calls": [call]}, "finish_reason": "tool_calls"}],
            },
        )

    model = BrowserModel("controlled", "owned-test", "https://fixture.invalid/v1", 0, 0, "chat_completions")
    async with AsyncOpenAI(api_key=model.api_key, base_url=model.base_url, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))) as client:
        assert await model.choose(client, "test", {}) == Finish(success=True, text="OK")
    assert client.is_closed()


@pytest.mark.parametrize("provider", ["OpenAI", "VolcEngine"])
@pytest.mark.parametrize("timeout", [False, True])
async def test_background_uses_one_text_only_sdk_request_even_on_timeout(monkeypatch: pytest.MonkeyPatch, provider: str, timeout: bool) -> None:
    requests: list[dict[str, Any]] = []
    params: dict[str, Any] = {"size": "1024x1024", "output_format": "png"}
    if provider == "OpenAI":
        model, driver_type = "gpt-image-2.6-sunburst", OpenAIImage
        params.update(quality="low", n=1)
    else:
        model, driver_type = "doubao-seedream-5-5-261028", VolcEngineImage
    expected = {"model": model, "prompt": "controlled", **params}
    if provider == "VolcEngine":
        expected["response_format"] = "b64_json"

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/images/generations" and request.method == "POST"
        requests.append(json.loads(request.content))
        if timeout:
            raise httpx2.ReadTimeout("synthetic timeout", request=request)
        image = base64.b64encode(b"\x89PNG\r\n\x1a\ncontrolled").decode()
        return httpx2.Response(200, json={"created": 1, "data": [{"b64_json": image}]})

    transport = httpx2.MockTransport(respond)
    monkeypatch.setattr(httpx2.AsyncClient, "_transport_for_url", lambda self, url: transport)
    driver = driver_type("owned-test", model, "https://fixture.invalid/v1")
    async with driver.async_client as client:
        assert client.max_retries == 0
        if timeout:
            with pytest.raises(APITimeoutError):
                await driver.async_generate("controlled", **params)
        else:
            assert len((await driver.async_generate("controlled", **params)).images) == 1
    assert client.is_closed() and requests == [expected]


async def test_image_sdk_transmits_markup_and_masks_as_distinct_png_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[bytes] = []
    image = b"\x89PNG\r\n\x1a\n" + b"controlled"

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/images/edits"
        assert request.headers["content-type"].startswith("multipart/form-data")
        calls.append(request.content)
        return httpx2.Response(200, json={"created": 1, "data": [{"b64_json": base64.b64encode(image).decode()}]})

    def sdk(**kwargs: Any) -> AsyncOpenAI:
        return AsyncOpenAI(**kwargs, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)))

    monkeypatch.setattr("core.llm.image_generation.AsyncOpenAI", sdk)
    driver = OpenAIImage("owned-test", "gpt-image-2.6-sunburst", "https://fixture.invalid/v1")
    async with driver.async_client:
        for name in ("markup", "mask"):
            await driver.async_generate("test", [InputImage(data=image, mime_type="image/png", name="source.png")], **{name: (name + ".png", image, "image/png")})
    assert len(calls) == 2
    for part, present, absent in [(calls[0], b"markup", b"mask"), (calls[1], b"mask", b"markup")]:
        assert b'filename="source.png"' in part and b'name="' + present + b'"' in part and b'name="' + absent + b'"' not in part


async def test_new_api_clients_preserve_private_transport_options() -> None:
    with new_api.sync_client("owned-test", "https://fixture.invalid/path") as sync:
        assert not sync._client.trust_env and not sync._client.follow_redirects
    async with new_api.async_client("owned-test", "https://fixture.invalid/path") as client:
        assert not client._client.trust_env and not client._client.follow_redirects
