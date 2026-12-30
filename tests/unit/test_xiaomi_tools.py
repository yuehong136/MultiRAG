"""Exercise the registered Xiaomi adapter through the OpenAI SDK transport."""

import json
from typing import Any

import httpx2
import pytest

from common import model_http
from core.llm import ChatModel


@pytest.mark.parametrize("name", ["mimo-v2.5", "mimo-v2.5-pro"])
@pytest.mark.parametrize("stream", [False, True])
async def test_xiaomi_tool_round_trip(monkeypatch: pytest.MonkeyPatch, name: str, stream: bool) -> None:
    tools = [{"type": "function", "function": {"name": "search", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}}}}]
    requests: list[dict[str, Any]] = []
    calls: list[tuple[str, dict[str, Any]]] = []

    class Session:
        async def tool_call_async(self, tool: str, arguments: dict[str, Any]) -> str:
            calls.append((tool, arguments))
            return "result"

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["api-key"] == "fixture" and "Authorization" not in request.headers
        payload = json.loads(request.content)
        requests.append(payload)
        assert payload["model"] == name and payload.get("stream", False) is stream
        assert payload.get("stream_options") == ({"include_usage": True} if stream else None)
        assert payload["tools"] == tools and payload["tool_choice"] == "auto"
        initial = len(requests) == 1
        reason = "tool_calls" if initial else "stop"
        call = {"type": "function", "id": "call-1", "function": {"name": "search", "arguments": '{"q":"term"}'}}
        base = {"id": "mimo-call", "model": name, "created": 1}
        usage = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
        if not stream:
            message = {"role": "assistant", "content": None, "tool_calls": [call]} if initial else {"role": "assistant", "content": "answer"}
            return httpx2.Response(200, json={**base, "object": "chat.completion", "usage": usage, "choices": [{"index": 0, "message": message, "finish_reason": reason}]})
        deltas = (
            [
                {"tool_calls": [{**call, "index": 0, "function": {"name": "search", "arguments": '{"q":'}}]},
                {"tool_calls": [{"index": 0, "function": {"arguments": '"term"}'}}]},
            ]
            if initial
            else [{"content": "ans"}, {"content": "wer"}]
        )
        chunks = [{"choices": [{"index": 0, "delta": delta, "finish_reason": None}]} for delta in deltas]
        chunks += [{"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]}, {"choices": [], "usage": usage}]
        body = "".join("data: " + json.dumps({**base, "object": "chat.completion.chunk", **chunk}) + "\n\n" for chunk in chunks)
        return httpx2.Response(200, text=body + "data: [DONE]\n\n", headers={"Content-Type": "text/event-stream"})

    monkeypatch.setattr(model_http.AsyncSDKTransport, "handle_async_request", httpx2.MockTransport(respond).handle_async_request)
    adapter = ChatModel["Xiaomi"]("fixture", name, "https://model.invalid/v1", max_retries=0)
    history = [{"role": "user", "content": "query"}]
    try:
        adapter.bind_tools(Session(), tools)
        if stream:
            parts = [part async for part in adapter.async_chat_streamly_with_tools("", history)]
            assert parts[-3:] == ["ans", "wer", 10]
        else:
            text, count = await adapter.async_chat_with_tools("", history)
            assert text.endswith("answer") and count == 10
    finally:
        await adapter.async_client.close()
        adapter.client.close()
    assert history == [{"role": "user", "content": "query"}] and calls == [("search", {"q": "term"})]
    assert len(requests) == 2
    assistant, result = requests[1]["messages"][-2:]
    assert assistant["role"] == "assistant" and assistant["tool_calls"][0]["id"] == "call-1"
    assert result["role"] == "tool" and result["tool_call_id"] == "call-1" and "result" in result["content"]
