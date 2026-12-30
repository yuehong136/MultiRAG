from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
import requests

from common import model_http
from core.llm import ChatModel, CvModel, EmbeddingModel, RerankModel, chat


@pytest.mark.parametrize("mode", ["plain", "stream", "partial", "cancel"])
async def test_nvidia_stale_endpoint_and_retry_owner(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    failure = RuntimeError("FuNcTiOn abc NOT FOUND FOR ACCOUNT fixture-key")

    async def chunks() -> AsyncIterator[Any]:
        if mode == "partial":
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="partial"))])
        raise failure

    async def send(**options: Any) -> Any:
        calls.append(options)
        if mode == "cancel":
            raise asyncio.CancelledError
        if not options.get("stream"):
            raise failure
        return chunks()

    monkeypatch.setattr(chat.litellm, "acompletion", send)
    model = ChatModel["NVIDIA"]("fixture-key", "org/model", "https://nim.invalid/v1", provider="NVIDIA", max_retries=0)
    history = [{"role": "user", "content": "test"}]
    if mode == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await model.async_chat("", history, {})
    else:
        if mode == "plain":
            msg, tokens = await model.async_chat("", history, {})
            assert tokens == 0
        else:
            result = [item async for item in model.async_chat_streamly("", history, {})]
            assert isinstance(result[-1], int)
            if mode == "partial":
                assert result[:-2] == ["partial"]
            msg = str(result[-2])
        assert "Free Endpoint" in msg and "fixture-key" not in msg
    assert len(calls) == 1 and calls[0]["num_retries"] == calls[0]["max_retries"] == 0
    assert calls[0]["api_base"] == "https://nim.invalid/v1"
    assert "Free Endpoint" not in model._terminal_error(ValueError("function missing"))
    other = ChatModel["OpenAI"]("x", "model", provider="OpenAI")
    assert "Free Endpoint" not in other._terminal_error(failure)


@pytest.mark.parametrize("mode", ["plain", "stream", "partial"])
async def test_nvidia_vision_sdk_messages_and_stream_usage(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    usage = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}

    async def send(_self: model_http.AsyncSDKTransport, request: httpx2.Request) -> httpx2.Response:
        calls.append((request.url.path, json.loads(request.content)))
        assert request.headers["authorization"] == "Bearer fixture-key"
        if mode == "plain":
            return httpx2.Response(200, json={"choices": [{"index": 0, "message": {"role": "assistant", "content": "answer"}}], "usage": usage})
        frames = [{"choices": [{"delta": {"content": "first"}, "index": 0}]}]
        frames.append({"error": {"message": "interrupted"}} if mode == "partial" else {"choices": [], "usage": usage})
        data = "".join("data: " + json.dumps(item) + "\n\n" for item in frames)
        return httpx2.Response(200, text=data + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(model_http.AsyncSDKTransport, "handle_async_request", send)
    model = CvModel["NVIDIA"]("fixture-key", "org/group/model", base_url="http://127.0.0.1:1/private")
    history = [{"role": "user", "content": "describe"}]
    options = {"temperature": 0.2, "extra_body": {"top_p": 0.3, "stream": False, "model": "replacement"}}
    before = deepcopy((history, options))
    images = ["data:image/png;base64,YQ=="]
    try:
        if mode == "plain":
            assert await model.async_chat("system", history, options, images) == ("answer", 5)
        else:
            result = [item async for item in model.async_chat_streamly("system", history, options, images)]
            if mode == "partial":
                assert result[0] == "first" and "**ERROR**" in str(result[1]) and "first" not in str(result[1]) and result[-1] == 0
            else:
                assert result == ["first", 5]
        assert before == (history, options)
        [(path, body)] = calls
        assert path == "/private/v1/chat/completions"
        assert body["model"] == "org/group/model" and body["temperature"] == 0.2 and body["top_p"] == 0.3
        assert body.get("stream", False) == (mode != "plain")
        assert body["messages"][0] == {"role": "system", "content": "system"}
        assert {item["type"] for item in body["messages"][1]["content"]} == {"text", "image_url"}
    finally:
        model.client.close()
        await model.async_client.close()


@pytest.mark.parametrize("root", ["https://nim.invalid/sub", "https://nim.invalid/sub/v1/", "https://nim.invalid/sub/v1/embeddings/"])
def test_private_embedding_keeps_alias_and_usage(monkeypatch: pytest.MonkeyPatch, root: str) -> None:
    sent = []

    def post(url: str, **kwargs: Any) -> requests.Response:
        assert kwargs["timeout"] == 30
        body = kwargs["json"]
        assert body["encoding_format"] == "float" and body["truncate"] == "END"
        sent.append((url, body["input_type"], body["model"]))
        rows = [{"index": i, "embedding": [int(value), 1]} for i, value in enumerate(body["input"])]
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"data": rows[::-1], "usage": {"prompt_tokens": len(rows), "total_tokens": len(rows)}}).encode()
        return response

    monkeypatch.setattr(model_http, "post", post)
    alias = "nvidia/embed-qa-4"
    model = EmbeddingModel["NVIDIA"]("fixture", alias, root)
    values, count = model.encode([str(i) for i in range(33)])
    assert count == 33 and values[:, 0].tolist() == list(range(33))
    query, count = model.encode_queries("45")
    assert count == 1 and query.tolist() == [45, 1]
    assert sent == [("https://nim.invalid/sub/v1/embeddings", kind, alias) for kind in ("passage", "passage", "passage", "query")]
    assert EmbeddingModel["NVIDIA"]("fixture", alias).model_name == "NV-Embed-QA"


@pytest.mark.parametrize("root", ["https://nim.invalid/sub", "https://nim.invalid/sub/v1/", "https://nim.invalid/sub/v1/ranking/"])
def test_nvidia_rerank_paths(root: str) -> None:
    model = "nvidia/llama-3.2-nv-rerankqa-1b-v2"
    assert RerankModel["NVIDIA"]("fixture", model, root).base_url == "https://nim.invalid/sub/v1/ranking"
    assert RerankModel["NVIDIA"]("fixture", model).base_url == "https://ai.api.nvidia.com/v1/retrieval/nvidia/llama-3_2-nv-rerankqa-1b-v2/reranking"
