"""Exercise the production adapter through LiteLLM to its final HTTP request."""

import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from core.advanced_rag.knowlege_compile._common import knowledge_compile_gen_conf
from core.llm import ChatModel


@pytest.mark.parametrize(
    ("configuration", "expected"),
    [
        ({}, None),
        ({"max_tokens": 29}, 29),
        ({"max_completion_tokens": "53", "max_tokens": 31}, 53),
        ({"max_completion_tokens": None, "max_tokens": 47}, 47),
        ({"max_completion_tokens": False, "max_tokens": 31}, None),
        ({"max_tokens": True}, None),
        ({"max_tokens": 0}, None),
        ({"max_tokens": -1}, None),
        ({"max_completion_tokens": "many"}, None),
        ({"max_completion_tokens": 11.2}, None),
        ({"max_completion_tokens": float("inf")}, None),
    ],
)
def test_deepseek_output_limit(configuration: dict[str, Any], expected: int | None) -> None:
    driver = ChatModel["DeepSeek"]("fixture", "deepseek-v4-flash", "https://fixture.invalid/v1", provider="DeepSeek", max_retries=0)
    before = deepcopy(configuration)
    cleaned = driver._clean_conf(configuration)
    assert cleaned == ({} if expected is None else {"max_tokens": expected})
    assert cleaned == driver._clean_conf(cleaned)
    assert configuration == before


@pytest.mark.parametrize("stream", [False, True])
async def test_deepseek_compiler_and_chat_limits_on_wire(monkeypatch: pytest.MonkeyPatch, stream: bool) -> None:
    calls: list[dict[str, Any]] = []
    name = "deepseek-v4-flash"

    async def send(client: httpx.AsyncClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        assert request.url.host == "fixture.invalid"
        calls.append(json.loads(request.content))
        choice = {"index": 0, "finish_reason": "stop", "delta" if stream else "message": {"role": "assistant", "content": "OK"}}
        body = {
            "id": "deepseek-fixture",
            "created": 1,
            "model": name,
            "choices": [choice],
            "object": "chat.completion.chunk" if stream else "chat.completion",
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        }
        if stream:
            return httpx.Response(200, content=f"data: {json.dumps(body)}\n\ndata: [DONE]\n\n", headers={"content-type": "text/event-stream"}, request=request)
        return httpx.Response(200, json=body, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    model = ChatModel["DeepSeek"]("fixture", name, "https://fixture.invalid/v1", provider="DeepSeek", max_retries=0)
    compiled = knowledge_compile_gen_conf(SimpleNamespace(llm_name=name), {"max_tokens": 128, "temperature": 0.2})
    zero = dict.fromkeys(("temperature", "top_p", "presence_penalty", "frequency_penalty"), 0)
    options = [(compiled, {}), ({"max_tokens": 37}, {}), ({"max_completion_tokens": 39}, {"max_tokens": 33}), ({}, {}), ({**zero, "max_tokens": 0, "unsupported": True}, {})]
    original = deepcopy(options)
    for conf, kwargs in options:
        history = [{"role": "user", "content": "ok"}]
        if stream:
            pieces = [part async for part in model.async_chat_streamly("", history, conf, **kwargs)]
            assert "OK" in pieces
        else:
            assert (await model.async_chat("", history, conf, **kwargs))[0] == "OK"
    assert options == original
    assert [entry.get("max_tokens") for entry in calls] == [32768, 37, 39, None, None]
    assert all("max_completion_tokens" not in entry for entry in calls)
    assert calls[0]["thinking"] == {"type": "disabled"}
    assert calls[0]["temperature"] == 0.2
    assert zero.keys().isdisjoint(calls[3])
    assert zero.items() <= calls[4].items()
    assert {"unsupported", "max_tokens"}.isdisjoint(calls[4])
    assert all("thinking" not in entry for entry in calls[1:])
