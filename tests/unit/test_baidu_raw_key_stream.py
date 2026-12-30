"""Baidu's active OpenAI-compatible adapter retains every streamed chunk."""

import json

import httpx2
import pytest

from common import model_http
from core.llm import ChatModel


async def test_baidu_raw_key_real_sdk_stream_preserves_all_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    from litellm.litellm_core_utils.logging_worker import GLOBAL_LOGGING_WORKER

    requests: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["Authorization"] == "Bearer fixture-baidu-raw"
        assert request.url.path == "/v2/chat/completions"
        body = json.loads(request.content)
        assert body["model"] == "ernie-fixture" and body["stream"] is True
        requests.append(request.url.path)
        chunks = [
            {"id": "fixture", "object": "chat.completion.chunk", "created": 1, "model": "ernie-fixture", "choices": [{"index": 0, "delta": {"content": value}, "finish_reason": None}]}
            for value in ("first", "second")
        ]
        chunks.append({"id": "fixture", "object": "chat.completion.chunk", "created": 1, "model": "ernie-fixture", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
        chunks.append(
            {"id": "fixture", "object": "chat.completion.chunk", "created": 1, "model": "ernie-fixture", "choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14}}
        )
        payload = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n"
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=payload)

    clients: list[httpx2.AsyncClient] = []
    new_client = model_http.async_sdk_client

    def capture(*args: str) -> httpx2.AsyncClient:
        client = new_client(*args)
        clients.append(client)
        return client

    monkeypatch.setattr(model_http, "async_sdk_client", capture)
    monkeypatch.setattr(model_http.AsyncSDKTransport, "handle_async_request", httpx2.MockTransport(handler).handle_async_request)
    model = ChatModel["BaiduYiyan"]("fixture-baidu-raw", "ernie-fixture", "https://fixture.invalid/v2", provider="BaiduYiyan", max_retries=0)
    GLOBAL_LOGGING_WORKER.start()
    try:
        result = [chunk async for chunk in model.async_chat_streamly("", [{"role": "user", "content": "hello"}], {})]
        assert result[:2] == ["first", "second"] and "".join(result[:-1]) == "firstsecond"
        assert isinstance(result[-1], int) and result[-1] == 14
        assert requests == ["/v2/chat/completions"]
    finally:
        await GLOBAL_LOGGING_WORKER.stop()
        await GLOBAL_LOGGING_WORKER.clear_queue()
        assert len(clients) == 1 and clients[0].is_closed and GLOBAL_LOGGING_WORKER._worker_task is None and not GLOBAL_LOGGING_WORKER._running_tasks
