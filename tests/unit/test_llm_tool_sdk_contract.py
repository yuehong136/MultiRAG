"""Exercise SDK decoding and continuation serialization at the HTTP boundary."""

import asyncio
import json
import os
import socket
import struct
import threading
import zlib
from collections.abc import AsyncIterator, Iterator
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openai.types.chat import ChatCompletionMessageToolCall
from openai.types.chat.chat_completion_chunk import ChoiceDeltaToolCall
from sqlalchemy.orm import Session

from api.db.services.llm_service import LLMBundle
from api.db.services.tenant_llm_service import TenantLangfuseService, TenantLLMService
from core.llm import ChatModel, chat
from core.llm.chat_model.models.deepseek_chat import DeepSeekChat
from core.llm.chat_model.tool_history import ToolHistoryMixin, ToolResult
from core.llm.tool_decorator import tool
from tests.support.openai_http import finish_test_logging, intercept_chat

pytestmark = pytest.mark.usefixtures("owned_model_http")

CALLS = [
    {"id": "call-first", "type": "function", "function": {"name": "first", "arguments": '{ "query": "中文", "n": 1 }'}},
    {"id": "call-second", "type": "function", "function": {"name": "second", "arguments": '{"query":"two"}'}},
]
TOOLS = [{"type": "function", "function": {"name": call["function"]["name"], "parameters": {"type": "object", "properties": {}}}} for call in CALLS]


class _ReasoningBase(chat.Base):
    def _need_reasoning_content_back(self) -> bool:
        return True


class _Session:
    def __init__(self) -> None:
        self.started: list[str] = []
        self.finished: list[str] = []
        self.arguments: list[dict[str, Any]] = []
        self.second_finished = asyncio.Event()

    def tool_call(self, name: str, arguments: dict[str, Any]) -> dict[str, str]:
        self.started.append(name)
        self.arguments.append(arguments)
        self.finished.append(name)
        return {"content": name}

    async def tool_call_async(self, name: str, arguments: dict[str, Any]) -> dict[str, str]:
        self.started.append(name)
        self.arguments.append(arguments)
        if name == "first":
            await asyncio.wait_for(self.second_finished.wait(), timeout=2)
        else:
            self.second_finished.set()
        self.finished.append(name)
        return {"content": name}


def _envelope(message: dict[str, Any], *, stream: bool, final: bool = False) -> dict[str, Any]:
    return {
        "id": "completion-fixture",
        "object": "chat.completion.chunk" if stream else "chat.completion",
        "created": 1,
        "model": "deepseek-chat",
        "choices": [{"index": 0, "delta" if stream else "message": message, "finish_reason": "stop" if final else "tool_calls"}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
    }


def _http_response(request: httpx.Request, *, stream: bool, final: bool) -> httpx.Response:
    if final:
        messages = [{"role": "assistant", "content": "answer", "reasoning_content": "final reason"}]
    elif not stream:
        messages = [{"role": "assistant", "content": None, "tool_calls": deepcopy(CALLS), "reasoning_content": "tool reason"}]
    else:
        # Reverse the fragment order to require index-based assembly rather than zip/order.
        messages = [
            {
                "role": "assistant",
                "reasoning_content": "tool ",
                "tool_calls": [{**deepcopy(call), "index": i, "function": {"name": call["function"]["name"], "arguments": call["function"]["arguments"][:5]}} for i, call in enumerate(CALLS)],
            },
            {"reasoning_content": "reason", "tool_calls": [{"index": i, "function": {"arguments": CALLS[i]["function"]["arguments"][5:]}} for i in [1, 0]]},
        ]
    if not stream:
        return httpx.Response(200, json=_envelope(messages[0], stream=False, final=final), request=request)
    content = "".join(f"data: {json.dumps(_envelope(message, stream=True, final=final))}\n\n" for message in messages) + "data: [DONE]\n\n"
    return httpx.Response(200, content=content, headers={"content-type": "text/event-stream"}, request=request)


@pytest.mark.parametrize(("backend", "registration"), [("sync", "legacy"), ("async", "legacy"), ("litellm", "legacy"), ("async", "decorated"), ("litellm", "decorated")])
@pytest.mark.parametrize("stream", [False, True])
async def test_sdk_tool_continuation_wire_contract(monkeypatch: pytest.MonkeyPatch, backend: str, registration: str, stream: bool) -> None:
    requests: list[dict[str, Any]] = []
    decoded_calls: list[Any] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "fixture.invalid"
        body = json.loads(request.content)
        assert bool(body.get("stream", False)) == stream
        requests.append(body)
        assert len(requests) <= 2
        return _http_response(request, stream=stream, final=len(requests) == 2)

    append_batch = ToolHistoryMixin._append_history_batch

    def capture(self: ToolHistoryMixin, history: list[dict[str, Any]], results: list[ToolResult], reasoning_content: str | None = None) -> list[dict[str, Any]]:
        decoded_calls.extend(result[0] for result in results)
        return append_batch(self, history, results, reasoning_content)

    # Keep real completion methods, SDK response decoding and request serialization.
    intercept_chat(monkeypatch, respond)
    monkeypatch.setattr(ToolHistoryMixin, "_append_history_batch", capture)
    monkeypatch.setenv("DEEPSEEK_API_BASE", "http://fixture.invalid/v1")
    model: Any
    if backend == "litellm":
        model = ChatModel["DeepSeek"]("fixture-key", "deepseek-chat", "http://fixture.invalid/v1", provider="DeepSeek", max_retries=0, max_rounds=1)
    else:
        model = (DeepSeekChat if backend == "sync" else _ReasoningBase)("fixture-key", "deepseek-chat", "http://fixture.invalid/v1", max_retries=0, max_rounds=1)
    session = _Session()
    if registration == "legacy":
        model.bind_tools(session, TOOLS)
    else:

        @tool
        async def first(query: str, n: int) -> dict[str, str]:
            return await session.tool_call_async("first", {"query": query, "n": n})

        @tool
        async def second(query: str) -> dict[str, str]:
            return await session.tool_call_async("second", {"query": query})

        model.bind_tools(tools=[first, second])
    history = [{"role": "user", "content": "hello"}]
    try:
        if backend == "sync":
            answer = "".join(part for part in model.chat_streamly_with_tools("", history, {}) if isinstance(part, str)) if stream else model.chat_with_tools("", history, {})[0]
        elif stream:
            answer = "".join([part async for part in model.async_chat_streamly_with_tools("", history, {}) if isinstance(part, str)])
        else:
            answer, tokens = await model.async_chat_with_tools("", history, {})
            assert tokens == 10
        assert "answer" in answer and "final reason" in answer
        assert "**ERROR**" not in answer
        assert session.started == ["first", "second"]
        assert session.finished == (["first", "second"] if backend == "sync" else ["second", "first"])
        assert session.arguments == [{"query": "中文", "n": 1}, {"query": "two"}]
        assert history == [{"role": "user", "content": "hello"}]
        assert len(requests) == 2
        messages = requests[1]["messages"]
        assert [message["role"] for message in messages] == ["user", "assistant", "tool", "tool"]
        assert messages[1]["content"] is None
        assert messages[1]["reasoning_content"] == "tool reason"
        assert messages[1]["tool_calls"] == ([{**call, "index": i} for i, call in enumerate(CALLS)] if stream else CALLS)
        assert messages[2:] == [{"role": "tool", "tool_call_id": call["id"], "content": json.dumps({"content": call["function"]["name"]})} for call in CALLS]
        assert len(decoded_calls) == 2
        if backend != "litellm":
            assert all(isinstance(call, ChoiceDeltaToolCall if stream else ChatCompletionMessageToolCall) for call in decoded_calls)
            if not stream:
                assert all(not hasattr(call, "index") for call in decoded_calls)
        else:
            assert all(type(call).__module__.startswith("litellm.") for call in decoded_calls)
            if not stream:
                assert all(getattr(call, "index", None) is None for call in decoded_calls)

        if not stream:
            # The single-call API has no active loop callers but shares the same contract.
            single_history: list[dict[str, Any]] = []
            model._append_history(single_history, decoded_calls[0], {"content": "first"}, reasoning_content="tool reason")
            assert single_history == [{"role": "assistant", "content": None, "tool_calls": [CALLS[0]], "reasoning_content": "tool reason"}, messages[2]]
    finally:
        if backend == "sync":
            model.client.close()
        elif backend == "async":
            model.client.close()
            await model.async_client.close()


@pytest.fixture
def loopback_llm(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    resolve = socket.getaddrinfo

    def local_only(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host not in ("127.0.0.1", b"127.0.0.1", "localhost", b"localhost", "::1", b"::1"):
            raise AssertionError("LLM provider escaped loopback")
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", local_only)
    state = SimpleNamespace(requests=[], paths=[], authorized=[], url="", final_content="answer", plain=False)
    evidence = Path(os.environ["B_MODEL_EVIDENCE_DIR"]) / f"{request.node.name}.json" if os.getenv("B_MODEL_EVIDENCE_DIR") else None
    if evidence:
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(json.dumps({"owner": request.node.name, "registered": "127.0.0.1:0", "status": "before-bind"}))

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.requests.append(body)
            state.paths.append(self.path)
            if "/deployments/" in self.path:
                state.authorized.append(self.headers.get("api-key") == "controlled-key" and "Authorization" not in self.headers)
            else:
                state.authorized.append(self.headers.get("Authorization") == "Bearer controlled-key")
            req = httpx.Request("POST", state.url + self.path)
            response = _http_response(req, stream=bool(body.get("stream")), final=state.plain or len(state.requests) == 2)
            if hasattr(state, "native"):
                response = _native_tool_response(state.native, state.stream, len(state.requests) == 2)
                if hasattr(state, "truncated"):
                    response = httpx.Response(200, content=state.truncated, headers={"content-type": "text/event-stream"})
            if body.get("model") == "groq/compound" and not body.get("stream"):
                # Groq returns the selected tier. The native SDK adapter reads it on both turns.
                response = httpx.Response(200, json={**response.json(), "service_tier": "on_demand"})
            if len(state.requests) == 2 and not body.get("stream") and not hasattr(state, "native"):
                payload = response.json()
                payload["choices"][0]["message"]["content"] = state.final_content
                response = httpx.Response(200, json=payload)
            self.send_response(200)
            self.send_header("Content-Type", response.headers.get("content-type", "application/json"))
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, name="test-llm-tool-loopback", daemon=True)
    state.url = f"http://127.0.0.1:{server.server_port}/v1"
    if evidence:
        evidence.write_text(json.dumps({"owner": request.node.name, "listener": state.url, "status": "bound"}))
    worker.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)
        with socket.socket() as probe:
            closed = probe.connect_ex(("127.0.0.1", server.server_port)) != 0
        assert not worker.is_alive() and closed
        if evidence:
            evidence.write_text(
                json.dumps({"owner": request.node.name, "listener": state.url, "status": "closed", "requests": len(state.requests), "threadAlive": worker.is_alive(), "listenerClosed": closed})
            )


def test_flash_choice_respects_turns_and_explicit_tool_policy() -> None:
    result = {"role": "tool", "tool_call_id": "call-1", "content": "done"}
    for model in ("qwen-flash", "openai/qwen-flash-2025-07-28"):
        assert chat._aliyun_tool_choice(model, [result], None) == "none"
        assert chat._aliyun_tool_choice(model, [result], "auto") == "none"
        assert chat._aliyun_tool_choice(model, [result], "required") == "required"
        assert chat._aliyun_tool_choice(model, [], "none") == "none"
        assert chat._aliyun_tool_choice(model, [result, {"role": "user", "content": "next"}], None) == "auto"
        assert chat._aliyun_tool_choice(model, [{"role": "tool"}], None) == "auto"
        named = {"type": "function", "function": {"name": "search"}}
        assert chat._aliyun_tool_choice(model, [result], named) == named
    assert chat._aliyun_tool_choice("qwen-plus", [result], None) == "auto"


@pytest.mark.parametrize(
    ("factory", "model_name"),
    [
        ("VLLM", "test-model"),
        pytest.param("302.AI", "gpt-3.5-turbo", id="302.AI"),
        pytest.param("Astraflow", "MiniMax-M2", id="Astraflow"),
        pytest.param("Avian", "deepseek/deepseek-v3.2", id="Avian"),
        pytest.param("BaiChuan", "Baichuan-M2", id="BaiChuan"),
        pytest.param("BaiduYiyan", "ernie-4.5", id="BaiduYiyan"),
        pytest.param("Azure-OpenAI", "gpt-4o", id="Azure-OpenAI"),
        pytest.param("CometAPI", "claude-sonnet-4-6", id="CometAPI"),
        pytest.param("DeepInfra", "deepseek-ai/DeepSeek-V3.2", id="DeepInfra"),
        pytest.param("FuturMix", "claude-haiku-4-5-20251001", id="FuturMix"),
        pytest.param("Groq", "groq/compound", id="Groq"),
        pytest.param("Tencent Hunyuan", "deepseek-v3.2", id="Tencent-Hunyuan"),
        pytest.param("Jiekou.AI", "deepseek-v4-flash", id="Jiekou.AI"),
        pytest.param("LongCat", "LongCat-2.0-Preview", id="LongCat"),
        pytest.param("LongCat", "LongCat-2.0", id="LongCat-2.0"),
        pytest.param("Mistral", "codestral-latest", id="Mistral"),
        pytest.param("n1n", "claude-sonnet-4-6", id="n1n"),
        pytest.param("NovitaAI", "deepseek/deepseek-v4-pro", id="NovitaAI"),
        pytest.param("NVIDIA", "deepseek-ai/deepseek-v4-flash", id="NVIDIA"),
        pytest.param("OpenRouter", "google/gemma-4-31b-it", id="OpenRouter"),
        pytest.param("OrcaRouter", "orcarouter/auto", id="OrcaRouter"),
        pytest.param("PPIO", "01-ai/yi-1.5-34b-chat", id="PPIO"),
        pytest.param("Perplexity", "sonar", id="Perplexity"),
        pytest.param("RAGcon", "chat", id="RAGcon"),
        pytest.param("Xinference", "local-chat", id="Xinference"),
        pytest.param("StepFun", "step-1-128k", id="StepFun"),
        pytest.param("TogetherAI", "Qwen/Qwen3-Coder-480B-A35B-Instruct-FP8", id="TogetherAI"),
        pytest.param("TokenPony", "deepseek-ocr", id="TokenPony"),
        pytest.param("Upstage", "solar-mini", id="Upstage"),
        pytest.param("xAI", "grok-3", id="xAI"),
        pytest.param("XunFei Spark", "spark-x", id="XunFei-Spark"),
        pytest.param("XunFei Spark", "spark-x2.5-1.7b", id="XunFei-MaaS"),
        pytest.param("GPUStack", "local-chat", id="GPUStack"),
        pytest.param("HuggingFace", "local-chat", id="HuggingFace"),
        pytest.param("LM-Studio", "local-chat", id="LM-Studio"),
        pytest.param("LocalAI", "local-chat", id="LocalAI"),
        pytest.param("ModelScope", "local-chat", id="ModelScope"),
        pytest.param("TokenHub", "gpt-4o-mini", id="TokenHub"),
        pytest.param("GreenPT", "glm-5.2", id="GreenPT"),
        pytest.param("aimlapi.com", "openai/gpt-4o", id="AIMLAPI"),
        ("OpenAI", "test-model"),
        ("Tongyi-Qianwen", "qwen-flash"),
        ("GiteeAI", "Qwen3"),
        ("VolcEngine", "doubao"),
        ("ZHIPU-AI", "glm-4"),
        ("HuaweiCloud", "DeepSeek-V3"),
        ("HuaweiCloud", "deepseek-v4-pro"),
        ("Qiniu", "deepseek/deepseek-v4-flash"),
        ("Jina", "jina-vlm"),
        ("SILICONFLOW", "qwen/qwen3-8b"),
        ("Tongyi-Qianwen", "qwen3-vl-plus"),
    ],
)
@pytest.mark.parametrize("registration", ["legacy", "decorated"])
@pytest.mark.parametrize("stream", [False, True])
async def test_bundle_tool_roundtrip_over_owned_loopback_http(monkeypatch: pytest.MonkeyPatch, db: Session, loopback_llm: Any, factory: str, model_name: str, registration: str, stream: bool) -> None:
    monkeypatch.setattr(TenantLangfuseService, "filter_by_tenant", classmethod(lambda cls, *args, **kwargs: None))
    usages: list[tuple[int, int]] = []

    async def record(cls: type[TenantLLMService], model_id: int, tokens: int) -> bool:
        usages.append((model_id, tokens))
        return True

    monkeypatch.setattr(TenantLLMService, "increase_usage_by_id_async", classmethod(record))
    credential = json.dumps({"api_key": "controlled-key", "endpoint_id": "ep-ark-test"}) if factory == "VolcEngine" else "controlled-key"
    if factory == "Azure-OpenAI":
        credential = json.dumps({"api_key": "controlled-key", "api_version": "2024-10-21"})
    if factory == "XunFei Spark" and model_name == "spark-x":
        credential = json.dumps({"spark_app_id": "fixture", "spark_api_key": "speech", "spark_api_password": "controlled-key", "spark_api_secret": "never-forward"})
    url = loopback_llm.url.removesuffix("/v1") if factory == "HuaweiCloud" else loopback_llm.url
    config = {"id": 17, "llm_name": model_name, "llm_factory": factory, "mdl_type": "chat", "api_key": credential, "api_base": url, "is_tools": True}
    bundle = LLMBundle(db, "controlled-tenant", config, max_retries=0, max_rounds=1)
    session = _Session()
    if registration == "legacy":
        bundle.bind_tools(session, TOOLS)
    else:

        @tool
        async def first(query: str, n: int) -> dict[str, str]:
            return await session.tool_call_async("first", {"query": query, "n": n})

        @tool
        async def second(query: str) -> dict[str, str]:
            return await session.tool_call_async("second", {"query": query})

        bundle.bind_tools(tools=[first, second])
    try:
        history = [{"role": "user", "content": "hello"}]
        mode = "enabled" if stream else "disabled"
        conf: dict[str, Any] = {"thinking": mode} if factory in {"HuaweiCloud", "Qiniu", "XunFei Spark"} else {}
        if model_name == "spark-x2.5-1.7b":
            conf["max_tokens"] = 37
        if stream:
            parts = [part async for part in bundle.async_chat_streamly("", history, conf)]
            answer = "".join(parts)
        else:
            answer = await bundle.async_chat("", history, conf)
        assert "answer" in answer and "**ERROR**" not in answer
        assert session.started == ["first", "second"] and session.finished == ["second", "first"]
        assert history == [{"role": "user", "content": "hello"}]
        assert len(loopback_llm.requests) == 2
        continuation = loopback_llm.requests[1]["messages"]
        assert [msg["role"] for msg in continuation] == ["user", "assistant", "tool", "tool"]
        assert continuation[1]["content"] is None
        assert all(item["type"] == "function" for item in loopback_llm.requests[0]["tools"])
        if factory == "Perplexity":
            assert loopback_llm.authorized == [True, True]
            assert loopback_llm.paths == ["/v1/sonar"] * 2
        if factory in {"Perplexity", "RAGcon", "Xinference", "VLLM", "XunFei Spark", "OrcaRouter", "TokenPony", "TokenHub", "TogetherAI", "StepFun", "PPIO", "Upstage", "xAI", "Qiniu", "VolcEngine"}:
            for body in loopback_llm.requests:
                assert body.get("stream_options") == ({"include_usage": True} if stream else None)
        if factory in {"Tencent Hunyuan", "XunFei Spark", "TokenPony", "TokenHub", "OrcaRouter", "aimlapi.com", "GreenPT", "LongCat"}:
            assert loopback_llm.authorized == [True, True]
            assert loopback_llm.paths == ["/v1/chat/completions"] * 2
            assert [body["model"] for body in loopback_llm.requests] == [model_name] * 2
        if factory in {"302.AI", "Astraflow", "Avian", "Azure-OpenAI", "BaiChuan", "BaiduYiyan", "CometAPI", "DeepInfra", "FuturMix", "Groq", "LongCat", "NVIDIA", "SILICONFLOW", "Tongyi-Qianwen"}:
            assert loopback_llm.authorized == [True, True]
            for body in loopback_llm.requests:
                assert body.get("stream_options") == ({"include_usage": True} if stream else None)
            if factory == "Azure-OpenAI":
                assert loopback_llm.paths == ["/v1/openai/deployments/gpt-4o/chat/completions?api-version=2024-10-21"] * 2
        if factory == "XunFei Spark":
            for body in loopback_llm.requests:
                assert body["thinking"] == {"type": mode}
                if model_name == "spark-x2.5-1.7b":
                    assert body["max_completion_tokens"] == 37 and "max_tokens" not in body
        if factory in {"HuaweiCloud", "Qiniu"}:
            for body in loopback_llm.requests:
                if model_name == "DeepSeek-V3":
                    assert "thinking" not in body and "reasoning_effort" not in body
                else:
                    assert body["thinking"] == {"type": mode}
                    assert body.get("reasoning_effort") == ("high" if stream else None)
        if factory in {"HuaweiCloud", "Jina", "Qiniu", "SILICONFLOW", "Tongyi-Qianwen"}:
            version = "v2" if factory == "HuaweiCloud" and model_name != "DeepSeek-V3" else "v1"
            assert loopback_llm.paths == [f"/{version}/chat/completions"] * 2
        if factory in {"GiteeAI", "VolcEngine", "ZHIPU-AI", "HuaweiCloud", "Qiniu", "Jina", "SILICONFLOW"}:
            assert loopback_llm.authorized == [True, True]
            expected_model = "ep-ark-test" if factory == "VolcEngine" else model_name
            if factory == "HuaweiCloud":
                expected_model = model_name.lower()
            assert [body["model"] for body in loopback_llm.requests] == [expected_model, expected_model]
            assert [item["id"] for item in continuation[1]["tool_calls"]] == ["call-first", "call-second"]
            assert [message["tool_call_id"] for message in continuation[2:]] == ["call-first", "call-second"]
            assert [json.loads(call["function"]["arguments"]) for call in continuation[1]["tool_calls"]] == [{"query": "中文", "n": 1}, {"query": "two"}]
        if model_name == "qwen3-vl-plus":
            assert [body["model"] for body in loopback_llm.requests] == [model_name] * 2
            assert all(body["enable_thinking"] is False for body in loopback_llm.requests)
        elif factory == "Tongyi-Qianwen":
            assert [body["model"] for body in loopback_llm.requests] == ["qwen-flash", "qwen-flash"]
            assert [body["tool_choice"] for body in loopback_llm.requests] == ["auto", "none"]
            assert [message["tool_call_id"] for message in loopback_llm.requests[1]["messages"][2:]] == ["call-first", "call-second"]
        else:
            assert loopback_llm.requests[1].get("tool_choice") != "none"
        # Each of the two provider rounds reports five tokens. Repeated
        # cumulative snapshots within a stream count only once for that round.
        assert usages == [(17, 10)]
    finally:
        if factory == "Mistral":
            # mistralai 0.4.2 wraps httpx, exposing close only on the inner client.
            bundle.mdl.client._client.close()
        elif hasattr(bundle.mdl, "client"):
            bundle.mdl.client.close()
        if hasattr(bundle.mdl, "async_client"):
            await bundle.mdl.async_client.close()


@pytest.fixture(autouse=True)
async def _close_litellm_logging_for_test_loop() -> AsyncIterator[None]:
    """Drain SDK callbacks before pytest closes this test's event loop."""
    yield
    await finish_test_logging()


@pytest.mark.parametrize("factory", ["VLLM", "OpenAI"])
async def test_bundle_empty_final_over_owned_loopback_http(monkeypatch: pytest.MonkeyPatch, db: Session, loopback_llm: Any, factory: str) -> None:
    monkeypatch.setattr(TenantLangfuseService, "filter_by_tenant", classmethod(lambda cls, *args, **kwargs: None))
    usages: list[tuple[int, int]] = []

    async def record(cls: type[TenantLLMService], model_id: int, tokens: int) -> bool:
        usages.append((model_id, tokens))
        return True

    monkeypatch.setattr(TenantLLMService, "increase_usage_by_id_async", classmethod(record))
    loopback_llm.final_content = None
    config = {"id": 17, "llm_name": "test-model", "llm_factory": factory, "mdl_type": "chat", "api_key": "controlled-key", "api_base": loopback_llm.url, "is_tools": True}
    bundle = LLMBundle(db, "controlled-tenant", config, max_retries=0, max_rounds=1)
    session = _Session()
    bundle.bind_tools(session, TOOLS)
    try:
        answer = await bundle.async_chat("", [{"role": "user", "content": "hello"}], {})
        assert answer.startswith("**ERROR**: MODEL_ERROR") and "without visible content" in answer
        assert session.started == ["first", "second"] and len(loopback_llm.requests) == 2
        assert usages == [(17, 10)]
    finally:
        if hasattr(bundle.mdl, "client"):
            bundle.mdl.client.close()
        if hasattr(bundle.mdl, "async_client"):
            await bundle.mdl.async_client.close()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("options", "expected"), [({}, False), ({"enable_thinking": True}, True), ({"enable_thinking": False}, False), ({"thinking": {"type": "enabled"}}, True)])
async def test_qwen3_choice_reaches_dashscope_http(loopback_llm: Any, stream: bool, options: dict[str, Any], expected: bool) -> None:
    model = ChatModel["Tongyi-Qianwen"]("controlled-key", "Qwen3-32B", loopback_llm.url, provider="Tongyi-Qianwen", max_retries=0)
    # The next call returns a normal answer instead of asking to invoke tools.
    loopback_llm.plain = True
    before = deepcopy(options)
    history = [{"role": "user", "content": "hello"}]
    if stream:
        answer = "".join([part async for part in model.async_chat_streamly("", history, options) if isinstance(part, str)])
    else:
        answer, _ = await model.async_chat("", history, options)
    assert "answer" in answer
    assert loopback_llm.authorized == [True]
    body = loopback_llm.requests[0]
    assert body["enable_thinking"] is expected
    assert "chat_template_kwargs" not in body and "thinking" not in body
    assert before == options


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("provider", "name", "options", "expected"),
    [
        ("Tongyi-Qianwen", "qwen3-vl-plus", {}, False),
        ("Tongyi-Qianwen", "qwen3-vl-plus", {"enable_thinking": True}, True),
        ("Tongyi-Qianwen", "QWEN3-VL-PLUS", {"thinking": {"type": "disabled"}}, False),
        ("Tongyi-Qianwen", "qwen3.5-plus", {"thinking": "enabled"}, True),
        ("Tongyi-Qianwen", "qwen-vl-v1", {}, None),
        ("HuaweiCloud", "qwen2.5-vl-72b", {}, None),
        ("aimlapi.com", "openai/gpt-4o", {}, None),
    ],
)
async def test_provider_vision_uses_registered_chat_endpoint(loopback_llm: Any, provider: str, name: str, options: dict[str, Any], expected: bool | None, stream: bool) -> None:
    from core.llm import CvModel

    loopback_llm.plain = True
    base = loopback_llm.url.removesuffix("/v1")
    model = CvModel[provider]("controlled-key", name, base_url=base)
    original = deepcopy(options)
    history = [{"role": "user", "content": "describe"}]
    image = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
    try:
        if stream:
            answer = "".join([part async for part in model.async_chat_streamly("", history, options, images=[image]) if isinstance(part, str)])
        else:
            answer, _ = await model.async_chat("", history, options, images=[image])
        assert answer == "answer" and loopback_llm.authorized == [True]
        assert loopback_llm.paths == ["/v2/chat/completions" if provider == "HuaweiCloud" else "/v1/chat/completions"]
        body = loopback_llm.requests[0]
        assert body["messages"][0]["content"][1]["image_url"]["url"] == image
        assert body["model"] == name
        if expected is None:
            assert "enable_thinking" not in body
        else:
            assert body["enable_thinking"] is expected
        assert options == original
    finally:
        await model.async_client.close()
        model.client.close()


def _native_tool_response(factory: str, stream: bool, final: bool) -> httpx.Response:
    if factory == "Gemini":
        parts = [{"text": "answer"}] if final else [{"functionCall": {"name": call["function"]["name"], "args": json.loads(call["function"]["arguments"])}} for call in CALLS]
        data: dict[str, Any] = {
            "candidates": [{"index": 0, "content": {"parts": parts, "role": "model"}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 3, "totalTokenCount": 5},
        }
        events = [data]
    else:
        usage = {"tokens": {"input_tokens": 2, "output_tokens": 3}}
        message: dict[str, Any] = {"role": "assistant", "content": [{"type": "text", "text": "answer"}] if final else []}
        if not final:
            message["tool_calls"] = CALLS
        reason = "COMPLETE" if final else "TOOL_CALLS"
        data = {"id": "turn", "message": message, "finish_reason": reason, "usage": usage}
        events = [{"type": "message-start", "id": "turn", "delta": {"message": {"role": "assistant", "content": []}}}]
        if final:
            events.extend(
                [
                    {"type": "content-start", "index": 0, "delta": {"message": {"content": {"type": "text", "text": ""}}}},
                    {"type": "content-delta", "index": 0, "delta": {"message": {"content": {"text": "answer"}}}},
                    {"type": "content-end", "index": 0},
                ]
            )
        else:
            for index, call in enumerate(CALLS):
                fn = call["function"]
                events.append({"type": "tool-call-start", "index": index, "delta": {"message": {"tool_calls": {**call, "function": {"name": fn["name"], "arguments": ""}}}}})
                for part in (fn["arguments"][:5], fn["arguments"][5:]):
                    events.append({"type": "tool-call-delta", "index": index, "delta": {"message": {"tool_calls": {"function": {"arguments": part}}}}})
                events.append({"type": "tool-call-end", "index": index})
        events.append({"type": "message-end", "delta": {"finish_reason": reason, "usage": usage}})
    if stream:
        return httpx.Response(200, content="".join(f"data: {json.dumps(event)}\n\n" for event in events), headers={"content-type": "text/event-stream"})
    return httpx.Response(200, json=data)


@pytest.mark.parametrize(("factory", "model"), [("Cohere", "command-a-03-2025"), ("Gemini", "gemini-2.5-flash")])
@pytest.mark.parametrize("stream", [False, True])
async def test_native_tool_roundtrip_with_parallel_calls(monkeypatch: pytest.MonkeyPatch, db: Session, loopback_llm: Any, factory: str, model: str, stream: bool) -> None:
    monkeypatch.setattr(TenantLangfuseService, "filter_by_tenant", classmethod(lambda cls, *args, **kwargs: None))
    usages: list[int] = []

    async def record(cls: type[TenantLLMService], model_id: int, tokens: int) -> bool:
        usages.append(int(tokens))
        return True

    monkeypatch.setattr(TenantLLMService, "increase_usage_by_id_async", classmethod(record))
    loopback_llm.native = factory
    loopback_llm.stream = stream
    root = loopback_llm.url.removesuffix("/v1")
    url = root + ("/v2/chat" if factory == "Cohere" else "/v1beta")
    cfg = {"id": 17, "llm_name": model, "llm_factory": factory, "mdl_type": "chat", "api_key": "controlled-key", "api_base": url, "is_tools": True}
    bundle = LLMBundle(db, "controlled-tenant", cfg, max_retries=0, max_rounds=1)
    session = _Session()
    bundle.bind_tools(session, TOOLS)
    history = [{"role": "user", "content": "hello"}]
    if stream:
        answer = "".join([piece async for piece in bundle.async_chat_streamly("", history, {})])
    else:
        answer = await bundle.async_chat("", history, {})
    assert "answer" in answer and "**ERROR**" not in answer
    assert session.arguments == [{"query": "中文", "n": 1}, {"query": "two"}]
    assert len(loopback_llm.requests) == 2 and loopback_llm.requests[0]["tools"]
    assert history == [{"role": "user", "content": "hello"}]
    continuation = loopback_llm.requests[1]
    if factory == "Cohere":
        assert loopback_llm.paths == ["/v2/chat"] * 2
        assert loopback_llm.authorized == [True, True]
        assert [body["model"] for body in loopback_llm.requests] == [model, model]
        assert [m["tool_call_id"] for m in continuation["messages"] if m["role"] == "tool"] == ["call-first", "call-second"]
    else:
        assert all("/models/gemini-2.5-flash:" in path for path in loopback_llm.paths)
        assert [part["function_response"]["name"] for entry in continuation["contents"] for part in entry["parts"] if "function_response" in part] == ["first", "second"]
    assert usages == [10]


@pytest.mark.parametrize("ending", ["", "error", "message-end", "repeated", "malformed"])
async def test_cohere_broken_stream_never_executes_partial_calls(loopback_llm: Any, ending: str) -> None:
    start = {"type": "tool-call-start", "index": 0, "delta": {"message": {"tool_calls": CALLS[0]}}}
    events = [start]
    if ending == "repeated":
        events.append(start)
    elif ending:
        events.append({"type": ending, "delta": {"finish_reason": "TOOL_CALLS", "message": {"text": "sensitive-provider-message"}}})
    loopback_llm.native = "Cohere"
    loopback_llm.stream = True
    loopback_llm.truncated = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    if ending == "malformed":
        loopback_llm.truncated = "data: {invalid-sensitive-response\n\n"
    model = ChatModel["Cohere"]("controlled-key", "command-a-03-2025", loopback_llm.url.removesuffix("/v1") + "/v2/chat", provider="Cohere", max_retries=0, max_rounds=1)
    session = _Session()
    model.bind_tools(session, TOOLS)
    result = "".join(piece for piece in [part async for part in model.async_chat_streamly_with_tools("", [{"role": "user", "content": "hi"}], {})] if isinstance(piece, str))
    assert "**ERROR**" in result and "sensitive" not in result and "controlled-key" not in result
    assert not session.started and len(loopback_llm.requests) == 1


def _bedrock_frame(event: str, payload: dict[str, Any]) -> bytes:
    headers = b""
    for key, value in ((b":message-type", b"event"), (b":event-type", event.encode()), (b":content-type", b"application/json")):
        headers += bytes([len(key)]) + key + struct.pack(">BH", 7, len(value)) + value
    data = json.dumps(payload).encode()
    prelude = struct.pack(">II", 16 + len(headers) + len(data), len(headers))
    frame = prelude + struct.pack(">I", zlib.crc32(prelude)) + headers + data
    return frame + struct.pack(">I", zlib.crc32(frame))


@pytest.mark.parametrize("stream", [False, True])
async def test_bedrock_converse_registered_usage(monkeypatch: pytest.MonkeyPatch, stream: bool) -> None:
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    requests: list[str] = []
    usage = {"inputTokens": 7, "outputTokens": 3, "totalTokens": 10}

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        assert request.url.host == "bedrock-runtime.us-east-1.amazonaws.com"
        assert request.headers["Authorization"].startswith("AWS4-HMAC-SHA256 ")
        assert json.loads(request.content)["messages"][0]["content"][0]["text"] == "question"
        if stream:
            events = [
                ("messageStart", {"role": "assistant"}),
                ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "answer"}}),
                ("contentBlockStop", {"contentBlockIndex": 0}),
                ("messageStop", {"stopReason": "end_turn"}),
                ("metadata", {"usage": usage, "metrics": {"latencyMs": 11}}),
            ]
            return httpx.Response(200, headers={"Content-Type": "application/vnd.amazon.eventstream"}, content=b"".join(_bedrock_frame(kind, body) for kind, body in events))
        return httpx.Response(200, json={"output": {"message": {"role": "assistant", "content": [{"text": "answer"}]}}, "stopReason": "end_turn", "usage": usage, "metrics": {"latencyMs": 11}})

    intercept_chat(monkeypatch, respond)
    model_id = "anthropic.claude-3-5-sonnet-20240620-v1:0"
    credentials = json.dumps({"auth_mode": "access_key_secret", "bedrock_ak": "local-key", "bedrock_sk": "local-secret", "bedrock_region": "us-east-1"})
    model = ChatModel["Bedrock"](credentials, model_id, provider="Bedrock", max_retries=0)
    messages = [{"role": "user", "content": "question"}]
    if stream:
        parts = [p async for p in model.async_chat_streamly("", messages, {"max_tokens": 128})]
        answer, total = "".join(parts[:-1]), parts[-1]
    else:
        answer, total = await model.async_chat("", messages, {"max_tokens": 128})
    assert len(requests) == 1 and requests[0].endswith("/converse-stream" if stream else "/converse")
    assert answer == "answer"
    assert (total, total.prompt, total.completion, total.calls) == (10, 7, 3, 1)
