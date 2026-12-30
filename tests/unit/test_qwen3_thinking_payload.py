"""Capture the provider's serialized request, after template and SDK overrides."""

import json
from copy import deepcopy
from typing import Any

import httpx
import pytest

from core.llm import ChatModel
from core.llm.chat_model.base import Base
from core.llm.chat_model.models.qwen_chat import QWenChat
from tests.support.openai_http import intercept_chat


@pytest.fixture
def requests_on_wire(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    requests: list[dict[str, Any]] = []

    def reply(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "fixture.invalid"
        body = json.loads(request.content)
        requests.append(body)
        stream = body.get("stream")
        event = {
            "id": "chatcmpl-answer",
            "model": body["model"],
            "object": "chat.completion.chunk" if stream else "chat.completion",
            "created": 1,
            "choices": [{"index": 0, ("delta" if stream else "message"): {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        }
        if stream:
            return httpx.Response(200, text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n", headers={"Content-Type": "text/event-stream"}, request=request)
        return httpx.Response(200, json=event, request=request)

    intercept_chat(monkeypatch, reply)
    return requests


def _assert_reasoning(requests: list[dict[str, Any]], *, native: bool) -> None:
    assert len(requests) == 2
    assert not requests[0].get("stream") and requests[1]["stream"]
    for body in requests:
        assert "thinking" not in body
        assert body["seed"] == 27
        if native:
            assert body["enable_thinking"] is True
            assert body["chat_template_kwargs"] == {"preserve": True}
        else:
            assert "enable_thinking" not in body
            assert body["chat_template_kwargs"] == {"preserve": True, "enable_thinking": True}


@pytest.mark.parametrize("provider", ["VLLM", "OpenAI-API-Compatible", "Tongyi-Qianwen", "SILICONFLOW"])
@pytest.mark.parametrize("name", ["Qwen/QWEN3-Max-Preview", "Qwen3.8-2.4T-A95B"])
async def test_required_thinking_wins_after_template_overrides(requests_on_wire: list[dict[str, Any]], provider: str, name: str) -> None:
    driver = ChatModel[provider]("fixture", name, "https://fixture.invalid/v1", provider=provider, max_retries=0)
    config: dict[str, Any] = {"thinking": "disabled", "extra_body": {"enable_thinking": False, "seed": 27}}
    template = {"enable_thinking": False, "preserve": True}
    original = deepcopy(config)
    messages = [{"role": "user", "content": "Reply OK"}]
    assert (await driver.async_chat("", messages, config, chat_template_kwargs=template))[0] == "OK"
    assert "OK" in [item async for item in driver.async_chat_streamly("", messages, config, chat_template_kwargs=template)]
    assert config == original and template == {"enable_thinking": False, "preserve": True}
    _assert_reasoning(requests_on_wire, native=provider in {"Tongyi-Qianwen", "SILICONFLOW"})


@pytest.mark.parametrize("driver_type", [Base, QWenChat])
@pytest.mark.parametrize("tools", [False, True])
def test_sync_sdk_uses_the_wire_contract(requests_on_wire: list[dict[str, Any]], driver_type: type[Base], tools: bool) -> None:
    driver = driver_type("fixture", "Qwen3-max-preview", "https://fixture.invalid/v1", max_retries=0)
    config: dict[str, Any] = {"thinking": "disabled", "extra_body": {"seed": 27, "chat_template_kwargs": {"enable_thinking": False, "preserve": True}}}
    original = deepcopy(config)
    messages = [{"role": "user", "content": "Reply OK"}]
    if tools:
        driver.tools = [{"type": "function", "function": {"name": "check", "parameters": {"type": "object"}}}]
        assert driver.chat_with_tools("", messages, config)[0] == "OK"
        assert "OK" in list(driver.chat_streamly_with_tools("", messages, config))
        assert all(body["tools"] == driver.tools for body in requests_on_wire)
    else:
        assert driver.chat("", messages, config)[0] == "OK"
        assert "OK" in list(driver.chat_streamly("", messages, config))
    assert config == original
    _assert_reasoning(requests_on_wire, native=driver_type is QWenChat)


@pytest.mark.parametrize("provider", ["OpenAI-API-Compatible", "Tongyi-Qianwen"])
async def test_tool_turns_recheck_templates_before_sending(requests_on_wire: list[dict[str, Any]], provider: str) -> None:
    driver = ChatModel[provider]("fixture", "qwen3-max-preview", "https://fixture.invalid/v1", provider=provider, max_retries=0)
    driver.tools = [{"type": "function", "function": {"name": "check", "parameters": {"type": "object"}}}]
    config: dict[str, Any] = {"enable_thinking": False, "extra_body": {"seed": 27}}
    template = {"enable_thinking": False, "preserve": True}
    messages = [{"role": "user", "content": "Reply OK"}]
    assert (await driver.async_chat_with_tools("", messages, config, chat_template_kwargs=template))[0] == "OK"
    assert "OK" in [item async for item in driver.async_chat_streamly_with_tools("", messages, config, chat_template_kwargs=template)]
    _assert_reasoning(requests_on_wire, native=provider == "Tongyi-Qianwen")
    assert all(body["tools"] == driver.tools for body in requests_on_wire)
