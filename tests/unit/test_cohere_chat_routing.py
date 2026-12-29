"""Cohere chat uses the chat API route for normal, streaming and tool calls."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from litellm import get_llm_provider

from common import model_http
from core.llm import ChatModel, EmbeddingModel, RerankModel, chat, cohere_tools


@pytest.mark.parametrize(
    ("stream", "tools", "version"),
    [
        pytest.param(False, False, "", id="False-False"),
        pytest.param(True, False, "", id="False-True"),
        pytest.param(False, True, "", id="True-False"),
        pytest.param(True, True, "", id="True-True"),
        pytest.param(True, True, "v1/", id="explicit-v1"),
        pytest.param(True, True, "v2/", id="explicit-v2"),
    ],
)
async def test_cohere_chat_completion_routes_explicit_provider(monkeypatch: pytest.MonkeyPatch, stream: bool, tools: bool, version: str) -> None:
    requests: list[dict[str, Any]] = []
    native_requests: list[httpx2.Request] = []
    native_stream = cohere_tools.stream_tools
    endpoint = f"https://private.invalid/{version}chat" if version else None

    async def chunks() -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="OK", tool_calls=None), finish_reason="stop")], usage=None)

    async def completion(**kwargs: Any) -> Any:
        requests.append(kwargs)
        return chunks() if stream else SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="OK", tool_calls=None), finish_reason="stop")], usage=None)

    @asynccontextmanager
    async def native_tools(options: dict[str, Any], timeout: int) -> AsyncIterator[AsyncIterator[Any]]:
        requests.append(options)
        async with native_stream(options, timeout) as response:
            yield response

    async def send(_transport: Any, request: httpx2.Request) -> httpx2.Response:
        native_requests.append(request)
        events = [
            {"type": "content-delta", "delta": {"message": {"content": {"text": "OK"}}}},
            {"type": "message-end", "delta": {"finish_reason": "COMPLETE"}},
        ]
        return httpx2.Response(200, text="".join(f"data: {json.dumps(event)}\n\n" for event in events), headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(model_http.AsyncSDKTransport, "handle_async_request", send)
    monkeypatch.setattr(cohere_tools, "stream_tools", native_tools)
    monkeypatch.setattr(chat.litellm, "acompletion", completion)
    model = ChatModel["Cohere"]("fixture-key", f"{version}custom-command", endpoint, provider="Cohere", max_retries=0)
    model.max_rounds = 1
    model.tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object", "properties": {}}}}]
    history = [{"role": "user", "content": "Hello"}]
    if stream:
        call = model.async_chat_streamly_with_tools if tools else model.async_chat_streamly
        parts = [part async for part in call("", history, {"temperature": 0})]
        assert "OK" in parts
    else:
        call = model.async_chat_with_tools if tools else model.async_chat
        answer, _usage = await call("", history, {"temperature": 0})
        assert answer == "OK"
    assert len(requests) == 1
    request = requests[0]
    assert request["model"] == f"cohere_chat/{version}custom-command"
    assert get_llm_provider(request["model"])[1] == "cohere_chat"
    assert request["api_key"] == "fixture-key" and request["num_retries"] == 0
    assert request["temperature"] == 0
    if endpoint:
        assert request["api_base"] == endpoint
    if stream and tools and version != "v1/":
        # V2 streams filter parameters before sending named SSE requests.
        assert len(native_requests) == 1
        http = native_requests[0]
        assert str(http.url) == (endpoint or "https://api.cohere.com/v2/chat")
        assert http.headers["authorization"] == "Bearer fixture-key"
        assert json.loads(http.content) == {"model": "custom-command", "messages": history, "stream": True, "tools": model.tools, "temperature": 0}
    else:
        assert not native_requests and request["drop_params"] is True
    assert request.get("stream", False) is stream
    if tools:
        assert request["tools"] == model.tools and request["tool_choice"] == "auto"
    else:
        assert "tools" not in request and "tool_choice" not in request


def test_cohere_embedding_and_rerank_keep_dedicated_adapters() -> None:
    assert ChatModel["Cohere"] is chat.LiteLLMBase
    assert EmbeddingModel["Cohere"].__module__ == "core.llm.embedding"
    assert RerankModel["Cohere"].__module__ == "core.llm.rerank"


@pytest.mark.parametrize("location", ["response", "delta", "event", "none", "bad"])
async def test_cohere_tool_usage_variants(location: str) -> None:
    event: dict[str, Any] = {"type": "message-end", "delta": {"finish_reason": "COMPLETE"}}
    usage = {"tokens": {"input_tokens": 4, "output_tokens": 2}}
    if location == "response":
        event["response"] = {"usage": usage}
        event["delta"]["usage"] = {"tokens": {"input_tokens": 99, "output_tokens": 99}}
    elif location == "delta":
        event["delta"]["usage"] = usage
    elif location == "event":
        event["usage"] = usage
    elif location == "bad":
        event["usage"] = {"tokens": {"input_tokens": True, "output_tokens": 2}}
    response = httpx2.Response(200, text="data: " + json.dumps(event) + "\n\n")
    if location == "bad":
        with pytest.raises(ValueError, match="Cohere usage"):
            await anext(cohere_tools._events(response))
        return
    (chunk,) = [chunk async for chunk in cohere_tools._events(response)]
    if location == "none":
        assert chunk.usage is None
    else:
        assert chunk.usage is not None and (chunk.usage.prompt_tokens, chunk.usage.completion_tokens, chunk.usage.total_tokens) == (4, 2, 6)
