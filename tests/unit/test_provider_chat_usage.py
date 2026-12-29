"""Provider usage at the registered model boundary over a private HTTP endpoint."""

import json
import os
import socket
import threading
from collections.abc import Iterator
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from common.exceptions import ModelException
from common.token_utils import chat_tokens_from_response, num_tokens_from_string
from core.llm import ChatModel, EmbeddingModel, RerankModel

pytestmark = pytest.mark.usefixtures("owned_model_http")


@pytest.fixture
def usage_provider(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    lookup = socket.getaddrinfo

    def local(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host not in ("127.0.0.1", b"127.0.0.1"):
            raise AssertionError("model escaped loopback")
        return lookup(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", local)
    state = SimpleNamespace(requests=[], reply={}, url="", truncated=False, thought=None)

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path.endswith("/messages"):
                authenticated = self.headers.get("x-api-key") == "local-key"
            elif "/deployments/" in self.path or getattr(state, "api_key_header", False):
                authenticated = self.headers.get("api-key") == "local-key" and "Authorization" not in self.headers
            else:
                authenticated = self.headers.get("Authorization") == "Bearer local-key"
            state.requests.append((self.path, authenticated, payload))
            if self.path.endswith("/messages") and payload.get("stream"):
                events = [
                    {
                        "type": "message_start",
                        "message": {"id": "msg-ok", "model": payload["model"], "role": "assistant", "type": "message", "usage": {"input_tokens": 5, "output_tokens": 0}, "content": []},
                    },
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "answer"}},
                    {"type": "content_block_stop", "index": 0},
                    {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 2}},
                    {"type": "message_stop"},
                ]
                data = "".join("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n" for event in events).encode()
            elif self.path.endswith("/api/show"):
                data = json.dumps({"model_info": {"llama.context_length": 8192}}).encode()
            elif self.path.endswith("/api/chat"):
                base = {"model": payload["model"], "created_at": "2026-01-01T00:00:00Z"}
                answer = {"message": {"role": "assistant", "content": "answer"}}
                done = {"done": True, "done_reason": "stop", "prompt_eval_count": 3, "eval_count": 5}
                if payload.get("stream"):
                    data = (json.dumps({**base, **answer, "done": False}) + "\n" + json.dumps({**base, "message": {"role": "assistant", "content": ""}, **done}) + "\n").encode()
                else:
                    data = json.dumps({**base, **answer, **done}).encode()
            elif payload.get("stream"):
                base = {"model": payload["model"], "id": "meter", "created": 1, "object": "chat.completion.chunk"}
                events = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": "answer"}, "finish_reason": None}]}]
                if getattr(state, "deltas", None):
                    events = [{"choices": [{"index": 0, "delta": item, "finish_reason": None}]} for item in state.deltas]
                if state.thought:
                    events.insert(0, {"choices": [{"index": 0, "delta": state.thought, "finish_reason": None}]})
                if not state.truncated:
                    events += [
                        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}},
                        {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8, "completion_tokens_details": {"reasoning_tokens": 2}}},
                    ]
                if getattr(state, "root_finish", None):
                    events[-2] = {"finish_reason": state.root_finish}
                if "/deployments/" in self.path and "stream_options" not in payload:
                    events = [{k: v for k, v in event.items() if k != "usage"} for event in events if event["choices"]]
                body = "".join("data: " + json.dumps({**base, **event}) + "\n\n" for event in events)
                data = (body + ("" if state.truncated else "data: [DONE]\n\n")).encode()
                if getattr(state, "native", False):
                    data = "".join(json.dumps({**base, **event}) + "\n" for event in events).encode()
            else:
                data = json.dumps(state.reply).encode()
            self.send_response(getattr(state, "status", 200))
            native = getattr(state, "native", False) or self.path.endswith("/api/chat")
            self.send_header("Content-Type", ("application/x-ndjson" if native else "text/event-stream") if payload.get("stream") else "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    evidence = Path(os.environ["B_MODEL_EVIDENCE_DIR"]) / f"{request.node.name}.json" if os.getenv("B_MODEL_EVIDENCE_DIR") else None
    if evidence:
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(json.dumps({"registered": "127.0.0.1:0", "status": "before-bind"}))
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        address = server.server_address
        thread = threading.Thread(target=server.serve_forever, name="provider-usage")
        thread.start()
        try:
            state.url = f"http://127.0.0.1:{address[1]}/private/v1"
            yield state
        finally:
            server.shutdown()
            thread.join(5)
    with socket.socket() as reader:
        assert reader.connect_ex(address) != 0
    assert not thread.is_alive()
    if evidence:
        evidence.write_text(json.dumps({"bound": address, "closed": True, "requests": len(state.requests)}))


@pytest.mark.parametrize("factory", ["Qiniu", "VolcEngine", "HuaweiCloud", "Mistral"])
async def test_provider_stream_records_last_snapshot(usage_provider: Any, factory: str) -> None:
    client = ChatModel[factory]("local-key", "chat", usage_provider.url, provider=factory, max_retries=0)
    conf: dict[str, Any] = {"temperature": 0}
    if factory == "VolcEngine":
        conf.update({"thinking": True, "reasoning_effort": "max"})
    try:
        parts = [part async for part in client.async_chat_streamly("", [{"role": "user", "content": "usage"}], conf)]
        assert "".join(parts[:-1]) == "answer"
        assert parts[-1] == 8 and parts[-1].calls == 1
        ((path, ok, body),) = usage_provider.requests
        assert path == "/private/v1/chat/completions" and ok and body["temperature"] == 0
        if factory in {"Qiniu", "VolcEngine"}:
            assert body["stream_options"] == {"include_usage": True}
            async with client._tool_response([{"role": "user", "content": "usage"}], {}, stream=True, allow_tools=False, chat_template_kwargs=None) as response:
                assert [row async for row in response]
            assert usage_provider.requests[-1][-1]["stream_options"] == {"include_usage": True}
        if factory == "VolcEngine":
            assert body["reasoning_effort"] == "max" and body["thinking"] == {"type": "enabled"}
            usage_provider.truncated = True
            parts = [part async for part in client.async_chat_streamly("", [{"role": "user", "content": "usage"}], {})]
            assert parts[0] == "answer" and "ERROR" in parts[-2]
    finally:
        await client.async_client.close()
        if close := getattr(client.client, "close", None):
            close()


@pytest.mark.parametrize("factory", ["HuaweiCloud", "SILICONFLOW"])
def test_rerank_usage_validated_after_complete_mapping(usage_provider: Any, factory: str) -> None:
    client = RerankModel[factory]("local-key", "bge-reranker-v2-m3", usage_provider.url)
    result = [{"index": 1, "relevance_score": 0.25}, {"index": 0, "relevance_score": 0.75}]
    meta = {"usage": {"prompt_tokens": 9, "total_tokens": 9}} if factory == "HuaweiCloud" else {"meta": {"tokens": {"input_tokens": 7, "output_tokens": 2}}}
    usage_provider.reply = {"results": result, **meta}
    rank, tokens = client.similarity("hi", ["1", "2"])
    assert rank.tolist() == [0.75, 0.25] and tokens == 9
    ((path, ok, body),) = usage_provider.requests
    assert path == "/private/v1/rerank" and ok and body["documents"] == ["1", "2"]
    if factory == "HuaweiCloud":
        assert "top_n" not in body and "return_documents" not in body
        usage_provider.reply["code"] = 400
        with pytest.raises(ValueError, match="provider returned an error"):
            client.similarity("hi", ["1", "2"])
        del usage_provider.reply["code"]
    result[0]["index"] = 0
    with pytest.raises(ValueError):
        client.similarity("hi", ["1", "2"])


@pytest.mark.parametrize("factory", ["HuaweiCloud", "SILICONFLOW"])
def test_embedding_usage_includes_prompt_only_snapshot(usage_provider: Any, factory: str) -> None:
    client = EmbeddingModel[factory]("local-key", "bge-m3", usage_provider.url)
    usage_provider.reply = {"data": [{"index": 1, "embedding": [1.0]}, {"index": 0, "embedding": [2.0]}], "usage": {"prompt_tokens": 7}}
    vectors, tokens = client.encode(["hi", "one"])
    assert vectors.tolist() == [[2.0], [1.0]] and tokens == 7
    ((path, ok, body),) = usage_provider.requests
    assert path == "/private/v1/embeddings" and ok and body["input"] == ["hi", "one"]
    if factory == "HuaweiCloud":
        from core.llm.embedding import ModelException

        usage_provider.reply["code"] = 400
        with pytest.raises(ModelException, match="provider returned an error"):
            client.encode(["hi", "one"])


@pytest.mark.parametrize(
    "factory",
    [
        "DeepSeek",
        "BaiChuan",
        "Groq",
        "StepFun",
        "Perplexity",
        "Qiniu",
        "Upstage",
        "TogetherAI",
        "TokenHub",
        "TokenPony",
        "RAGcon",
        "Xinference",
        "Xiaomi",
        "XunFei Spark",
        "ZHIPU-AI",
        "VLLM",
        "xAI",
        "LongCat",
        "NovitaAI",
        "OrcaRouter",
        "PPIO",
        "GiteeAI",
        "Jiekou.AI",
        "Tencent Hunyuan",
        "OpenRouter",
        "NVIDIA",
        "SILICONFLOW",
        "Tongyi-Qianwen",
        "Astraflow",
        "Astraflow-CN",
        "Avian",
        "DeepInfra",
        "CometAPI",
        "FuturMix",
        "BaiduYiyan",
        "302.AI",
        "OpenAI",
        "OpenAI-API-Compatible",
        "GreenPT",
        "GPUStack",
        "HuggingFace",
        "ModelScope",
        "LocalAI",
        "LM-Studio",
        "Jina",
        "MiniMax",
        "Mistral",
        "Moonshot",
        "n1n",
    ],
)
async def test_openai_usage_snapshots(usage_provider: Any, factory: str) -> None:
    usage_provider.api_key_header = factory == "Xiaomi"
    model = ChatModel[factory]("local-key", "sonar" if factory == "Perplexity" else "chat", usage_provider.url, provider=factory, max_retries=0)
    history = [{"role": "user", "content": "usage"}]
    usage_provider.reply = {
        "id": "ordinary",
        "created": 1,
        "object": "chat.completion",
        "model": "chat",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "answer"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
    }
    if factory == "Groq":
        usage_provider.reply["service_tier"] = "on_demand"
    try:
        answer, count = await model.async_chat("", history, {"temperature": 0})
        assert answer == "answer"
        assert (count, count.prompt, count.completion, count.calls) == (6, 4, 2, 1)
        result = [part async for part in model.async_chat_streamly("", history, {"temperature": 0})]
        assert "".join(result[:-1]) == "answer"
        total = result[-1]
        assert (total, total.prompt, total.completion, total.calls) == (8, 3, 5, 1)
        expected = "/private/v1/sonar" if factory == "Perplexity" else "/private/v1/chat/completions"
        assert all(path == expected and ok for path, ok, _ in usage_provider.requests), usage_provider.requests
        (_, _, normal), (_, _, streamed) = usage_provider.requests
        assert normal.get("stream_options") is None
        assert streamed["stream_options"] == {"include_usage": True}
    finally:
        if hasattr(model, "async_client"):
            await model.async_client.close()
            if close := getattr(model.client, "close", None):
                close()


@pytest.mark.parametrize("factory", ["BaiChuan", "NovitaAI", "PPIO", "Cohere", "CometAPI"])
def test_registered_vector_usage(usage_provider: Any, factory: str) -> None:
    endpoint = usage_provider.url
    cohort = factory == "Cohere"
    meta = {"tokens": {"input_tokens": 7, "output_tokens": 2}, "billed_units": {"input_tokens": 39}}
    usage_provider.reply = {
        "id": "vectors",
        "object": "list",
        "data": [{"object": "embedding", "index": 1, "embedding": [2.0]}, {"object": "embedding", "index": 0, "embedding": [1.0]}],
        "usage": {"prompt_tokens": 7, "total_tokens": 7},
    }
    if cohort:
        usage_provider.reply = {"id": "vectors", "response_type": "embeddings_by_type", "texts": ["a", "b"], "embeddings": {"float": [[1.0], [2.0]]}, "meta": meta}
    model = EmbeddingModel[factory]("local-key", "model", endpoint)
    vectors, count = model.encode(["a", "b"])
    assert vectors.tolist() == [[1.0], [2.0]] and count == (9 if cohort else 7)
    ((path, ok, body),) = usage_provider.requests
    assert path == ("/private/v1/embed" if cohort else "/private/v1/embeddings") and ok
    assert body["texts" if cohort else "input"] == ["a", "b"]
    if factory == "PPIO":
        assert body["encoding_format"] == "float"
    if factory in {"BaiChuan", "CometAPI"}:
        model.client.close()
        return
    usage_provider.reply = {"id": "rank", "results": [{"index": 1, "relevance_score": 0.3}, {"index": 0, "relevance_score": 0.7}]}
    if cohort:
        usage_provider.reply["meta"] = meta
    else:
        usage_provider.reply["usage"] = {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}
    client = RerankModel[factory]("local-key", "model", endpoint)
    rank, count = client.similarity("query", ["a", "b"])
    assert rank.tolist() == [0.7, 0.3] and count == 9
    path, ok, body = usage_provider.requests[-1]
    assert path == "/private/v1/rerank" and ok and body["top_n"] == 2
    usage_provider.reply["results"][0]["index"] = 0
    with pytest.raises(ValueError):
        client.similarity("query", ["a", "b"])


async def test_anthropic_messages_stream_usage(usage_provider: Any) -> None:
    model = ChatModel["Anthropic"]("local-key", "claude-sonnet-4-5-20250929", usage_provider.url, provider="Anthropic", max_retries=0)
    parts = [p async for p in model.async_chat_streamly("policy", [{"role": "user", "content": "usage"}], {"max_tokens": 128})]
    ((path, authenticated, body),) = usage_provider.requests
    assert path == "/private/v1/messages" and authenticated and body["stream"]
    assert body["system"] and body["messages"][0]["role"] == "user"
    assert "".join(parts[:-1]) == "answer"
    total = parts[-1]
    assert (total, total.prompt, total.completion, total.calls) == (7, 5, 2, 1)


@pytest.mark.parametrize("factory", ["GiteeAI", "Jina", "Jiekou.AI"])
def test_rank_snapshot_and_failure(usage_provider: Any, factory: str) -> None:
    client = RerankModel[factory]("local-key", "ranker", usage_provider.url + "/rerank")
    rows = [{"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.3}]
    usage_provider.reply = {"id": "r1", "results": rows, "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}}
    rank, count = client.similarity("rank", ["first", "second"])
    assert rank.tolist() == [0.3, 0.9] and count == 8
    ((path, ok, body),) = usage_provider.requests
    assert path == "/private/v1/rerank" and ok and body["top_n"] == 2
    assert "return_documents" not in body
    usage_provider.reply["usage"] = {"total_tokens": 0}
    assert client.similarity("rank", ["first", "second"])[1] == 0
    usage_provider.reply["results"] = [rows[0], rows[0]]
    with pytest.raises(ValueError):
        client.similarity("rank", ["first", "second"])


async def test_jina_registered_chat_usage(usage_provider: Any) -> None:
    model = ChatModel["Jina"]("local-key", "jina-vlm", usage_provider.url, max_retries=0)
    usage_provider.reply = {
        "id": "jina-chat",
        "model": "jina-vlm",
        "created": 1,
        "object": "chat.completion",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "answer", "reasoning_content": "thought"}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8},
    }
    try:
        answer, count = await model.async_chat("", [{"role": "user", "content": "usage"}], {})
        assert answer.endswith("answer") and (count, count.prompt, count.completion, count.calls) == (8, 3, 5, 1)
        ((path, ok, body),) = usage_provider.requests
        assert path == "/private/v1/chat/completions" and ok and not body.get("stream")
    finally:
        await model.async_client.close()
        model.client.close()


def test_jina_registered_multivector_usage(usage_provider: Any) -> None:
    model = EmbeddingModel["Jina"]("local-key", "jina-embeddings-v4", usage_provider.url)
    usage_provider.reply = {"data": [{"index": 0, "embeddings": [[1, 3], [3, 5]]}], "usage": {"total_tokens": 7}}
    vector, count = model.encode_queries("query")
    assert vector.tolist() == [2, 4] and count == 7
    ((path, ok, body),) = usage_provider.requests
    assert path == "/private/v1/embeddings" and ok
    assert body["return_multivector"] is True and body["task"] == "retrieval.query"
    usage_provider.reply["data"] = [{"index": 0, "embedding": [1, 2]}]
    result, count = model.encode(["document"])
    assert result.tolist() == [[1, 2]] and count == 7
    assert usage_provider.requests[-1][2]["task"] == "retrieval.passage"


@pytest.mark.parametrize("factory", ["GiteeAI", "Jiekou.AI", "OpenRouter"])
def test_registered_embedding_usage(usage_provider: Any, factory: str) -> None:
    model = EmbeddingModel[factory]("local-key", "embedding", usage_provider.url)
    usage_provider.reply = {"data": [{"index": 0, "embedding": [1, 2]}], "usage": {"prompt_tokens": 7, "total_tokens": 7}}
    try:
        vector, count = model.encode_queries("query")
        assert vector.tolist() == [1, 2] and count == 7
        result, count = model.encode(["document"])
        assert result.tolist() == [[1, 2]] and count == 7
        assert [(path, ok, body["input"]) for path, ok, body in usage_provider.requests] == [
            ("/private/v1/embeddings", True, ["query"]),
            ("/private/v1/embeddings", True, ["document"]),
        ]
    finally:
        if hasattr(model, "client"):
            model.client.close()


@pytest.mark.parametrize("field", ["reasoning", "reasoning_content"])
async def test_stepfun_reasoning_is_separate_from_billable_tokens(usage_provider: Any, field: str) -> None:
    model = ChatModel["StepFun"]("local-key", "step-3.5-flash", usage_provider.url, provider="StepFun", max_retries=0)
    history = [{"role": "user", "content": "usage"}]
    usage_provider.thought = {field: "note"}
    usage_provider.reply = {
        "id": "ordinary",
        "created": 1,
        "object": "chat.completion",
        "model": "step-3.5-flash",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": None, field: "note"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6, "completion_tokens_details": {"reasoning_tokens": 1}},
    }
    answer, count = await model.async_chat("", history, {}, with_reasoning=True)
    assert (answer, count, count.prompt, count.completion) == ("<think>note</think>", 6, 4, 2)
    result = [part async for part in model.async_chat_streamly("", history, {})]
    assert "".join(result[:-1]) == "<think>note</think>answer"
    assert (result[-1], result[-1].prompt, result[-1].completion) == (8, 3, 5)


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (None, (0, 0, 0, 0)),
        ({}, (0, 0, 0, 0)),
        ({"details": {}}, (0, 0, 0, 0)),
        ({"prompt_tokens": 0, "input_tokens": 88, "completion_tokens": 0, "output_tokens": 99}, (0, 0, 0, 1)),
        ({"input_tokens": 7, "output_tokens": 5}, (12, 7, 5, 1)),
        ({"prompt_tokens": 7, "output_tokens": 5, "total_tokens": 16}, (16, 0, 0, 1)),
        ({"input_tokens": 7, "total_tokens": 0}, (7, 7, 0, 1)),
        ({"completion_tokens": -1}, (0, 0, 0, 0)),
        ({"input_tokens": 0.5}, (0, 0, 0, 0)),
        ({"output_tokens": True}, (0, 0, 0, 0)),
        ({"inputTokens": 7, "outputTokens": 3, "totalTokens": 10}, (10, 7, 3, 1)),
        ({"inputTokens": 0, "outputTokens": 0}, (0, 0, 0, 1)),
        ({"inputTokens": 7, "outputTokens": 3, "totalTokens": 15}, (15, 0, 0, 1)),
    ],
)
def test_usage_precedence_and_absence(usage: dict[str, Any] | None, expected: tuple[int, int, int, int]) -> None:
    for response in ({"usage": usage}, SimpleNamespace(usage=SimpleNamespace(**usage) if usage is not None else None)):
        tokens = chat_tokens_from_response(response)
        assert (tokens, tokens.prompt, tokens.completion, tokens.calls) == expected


@pytest.mark.parametrize(("version", "supported"), [("2024-02-01", False), ("2024-09-01-preview", True), ("2024-10-21", True)])
async def test_azure_stream_usage_follows_selected_version(usage_provider: Any, version: str, supported: bool) -> None:
    credential = json.dumps({"api_key": "local-key", "api_version": version})
    model = ChatModel["Azure-OpenAI"](credential, "bound-chat", usage_provider.url, provider="Azure-OpenAI", max_retries=0)
    result = [part async for part in model.async_chat_streamly("", [{"role": "user", "content": "usage"}], {})]
    assert "".join(result[:-1]) == "answer"
    ((path, authorized, body),) = usage_provider.requests
    assert path == f"/private/v1/openai/deployments/bound-chat/chat/completions?api-version={version}" and authorized
    if supported:
        assert body["stream_options"] == {"include_usage": True}
        expected = (8, 3, 5, 1)
    else:
        assert "stream_options" not in body
        expected = (num_tokens_from_string("answer"), 0, 0, 1)
    assert (result[-1], result[-1].prompt, result[-1].completion, result[-1].calls) == expected


@pytest.mark.parametrize("enabled", [False, True])
async def test_siliconflow_stream_thinking_and_usage(usage_provider: Any, enabled: bool) -> None:
    model = ChatModel["SILICONFLOW"]("local-key", "Qwen/Qwen3-8B", usage_provider.url, provider="SILICONFLOW", max_retries=0)
    options = {"thinking": {"type": "enabled" if enabled else "disabled"}}
    output = [part async for part in model.async_chat_streamly("", [{"role": "user", "content": "usage"}], options)]
    assert "".join(output[:-1]) == "answer" and output[-1] == 8
    ((path, authorized, body),) = usage_provider.requests
    assert path == "/private/v1/chat/completions" and authorized
    assert body["enable_thinking"] is enabled and "thinking" not in body
    with pytest.raises(ValueError, match="boolean"):
        model._construct_completion_args(history=[], stream=True, tools=False, extra_body={"enable_thinking": "yes"})
    assert len(usage_provider.requests) == 1


def test_comet_vector_failure_redacts_upstream_and_never_retries_authentication(usage_provider: Any) -> None:
    usage_provider.status = 401
    usage_provider.reply = {"error": {"message": "private-payload local-key"}}
    model = EmbeddingModel["CometAPI"]("local-key", "embedding", usage_provider.url)
    try:
        with pytest.raises(ModelException) as exc:
            model.encode(["question"])
        assert "local-key" not in str(exc.value) and "private-payload" not in str(exc.value)
        ((path, ok, body),) = usage_provider.requests
        assert path == "/private/v1/embeddings" and ok and body["model"] == "embedding"
    finally:
        model.client.close()


@pytest.mark.parametrize(
    "credential", ['{"api_key":"private","api_version":"2024-10-21?token=private"}', '{"api_key":"private","api_version":false}', '{"api_version":"latest"}', '["private"]', '{"api_key":"private"']
)
def test_azure_chat_rejects_invalid_settings_before_sending(usage_provider: Any, credential: str) -> None:
    with pytest.raises(ValueError, match="Azure") as failure:
        ChatModel["Azure-OpenAI"](credential, "bound-chat", usage_provider.url, provider="Azure-OpenAI", max_retries=0)
    assert "private" not in str(failure.value) and not usage_provider.requests


@pytest.mark.parametrize("native", [False, True])
async def test_jina_vlm_reasoning_and_multimodal_history(usage_provider: Any, native: bool) -> None:
    usage_provider.native = native
    usage_provider.deltas = [{"type": "think", "content": "第一步</th"}, {"type": "think", "content": "ink>答"}, {"type": "think", "content": "案"}]
    history = [{"role": "user", "content": [{"type": "text", "text": "read"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}]
    before = deepcopy(history)
    model = ChatModel["Jina"]("local-key", "jina-vlm", usage_provider.url, max_retries=0)
    hosted = ChatModel["Jina"]("local-key", "jina-vlm", max_retries=0)
    try:
        system = {"role": "system", "content": "rules"}
        assert hosted._outbound_history([system, *history]) == [{"role": "user", "content": [{"type": "text", "text": "rules"}, *history[0]["content"]]}]
        parts = [part async for part in model.async_chat_streamly("rules", history, {"enable_thinking": True})]
        assert "".join(parts[:-1]) == "<think>第一步</think>答案"
        assert parts[-1] == 8 and parts[-1].calls == 1
        ((path, ok, request),) = usage_provider.requests
        assert path == "/private/v1/chat/completions" and ok and request["messages"] == [system, *history] and request["enable_thinking"] is True
        assert history == before
        usage_provider.deltas = [{"type": "think", "content": "pending</th"}]
        broken = [part async for part in model.async_chat_streamly("", history, {})]
        assert "ERROR" in broken[-2]
        assert len(usage_provider.requests) == 2
    finally:
        for client in (model, hosted):
            await client.async_client.close()
            client.client.close()


async def test_mistral_structured_thoughts_and_text(usage_provider: Any) -> None:
    model = ChatModel["Mistral"]("local-key", "mistral", usage_provider.url, max_retries=0)
    content = [{"type": "thinking", "thinking": [{"type": "text", "text": "推理"}]}, {"type": "text", "text": "答"}, {"type": "text", "text": "案"}]
    usage_provider.reply = {
        "id": "chat",
        "created": 1,
        "model": "mistral",
        "object": "chat.completion",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
    }
    usage_provider.deltas = [{"content": content}]
    history = [{"role": "user", "content": "ask"}]
    try:
        answer, count = await model.async_chat("", history, {})
        assert (answer, count, count.calls) == ("<think>推理</think>答案", 6, 1)
        parts = [part async for part in model.async_chat_streamly("", history, {})]
        assert "".join(parts[:-1]) == answer and parts[-1] == 8 and parts[-1].calls == 1
        usage_provider.deltas = [{"content": [{"type": "text", "text": 45}]}]
        broken = [part async for part in model.async_chat_streamly("", history, {})]
        assert "ERROR" in broken[-2]
    finally:
        await model.async_client.close()
        if close := getattr(model.client, "close", None):
            close()


@pytest.mark.parametrize("factory", ["GreenPT", "LM-Studio", "n1n", "LocalAI", "ModelScope", "OpenRouter"])
async def test_registered_reasoning_aliases_and_explicit_thinking(usage_provider: Any, factory: str) -> None:
    model = ChatModel[factory]("local-key", "chat", usage_provider.url, provider=factory, max_retries=0)
    if factory == "OpenRouter":
        usage_provider.deltas = [{"reasoning": "note", "reasoning_content": "duplicate", "content": "answer"}]
    elif factory in {"LocalAI", "ModelScope"}:
        usage_provider.deltas = [{"thinking": "note", "content": "answer"}]
    else:
        usage_provider.deltas = [{"reasoning_content": "note", "content": "answer"}]
    try:
        for enabled in (True, False):
            parts = [part async for part in model.async_chat_streamly("", [{"role": "user", "content": "query"}], {"enable_thinking": enabled})]
            assert "".join(parts[:-1]) == "<think>note</think>answer" and parts[-1] == 8
            body = usage_provider.requests[-1][-1]
            if factory in {"GreenPT", "LM-Studio", "n1n"}:
                assert body["thinking"] == {"type": "enabled" if enabled else "disabled"}
            if factory == "LocalAI":
                assert body["enable_thinking"] is enabled
    finally:
        if hasattr(model, "async_client"):
            await model.async_client.close()
            model.client.close()


async def test_ollama_registered_native_counters(usage_provider: Any) -> None:
    model = ChatModel["Ollama"]("local-key", "fixture", usage_provider.url, provider="Ollama", max_retries=0)
    messages = [{"role": "user", "content": "query"}]
    answer, count = await model.async_chat("", messages, {})
    assert (answer, count, count.prompt, count.completion) == ("answer", 8, 3, 5)
    parts = [part async for part in model.async_chat_streamly("", messages, {})]
    assert "".join(parts[:-1]) == "answer"
    assert (parts[-1], parts[-1].prompt, parts[-1].completion, parts[-1].calls) == (8, 3, 5, 1)
    # LiteLLM resolves limits for custom model names once using Ollama's
    # metadata endpoint. This must not become an extra generation.
    requests = usage_provider.requests
    assert [path for path, _, _ in requests].count("/private/v1/api/chat") == 2
    assert [body for path, _, body in requests if path.endswith("/api/show")] == [{"name": "fixture"}]
    assert len(requests) == 3
    assert all(ok and "stream_options" not in body for path, ok, body in requests if path.endswith("/api/chat"))


@pytest.mark.parametrize("factory", ["VolcEngine", "TokenPony", "Perplexity"])
async def test_provider_root_stop_and_nonstream_error(usage_provider: Any, factory: str) -> None:
    model = ChatModel[factory]("local-key", "sonar" if factory == "Perplexity" else "chat", usage_provider.url, provider=factory, max_retries=0)
    history = [{"role": "user", "content": "usage"}]
    usage_provider.reply = {
        "id": "failed",
        "created": 1,
        "object": "chat.completion",
        "model": "chat",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "partial"}, "finish_reason": "stop"}],
        "error": {"message": "private-provider-failure"},
        "usage": {"total_tokens": 7},
    }
    try:
        answer, count = await model.async_chat("", history)
        assert "ERROR" in answer and "private-provider-failure" not in answer and "partial" not in answer and count == 0
        usage_provider.root_finish = "stop"
        result = [part async for part in model.async_chat_streamly("", history, {})]
        assert "".join(result[:-1]) == "answer" and result[-1] == 8
        usage_provider.root_finish = "content_filter"
        result = [part async for part in model.async_chat_streamly("", history, {})]
        assert "ERROR" in result[-2] and result[-1] != 8
        assert len(usage_provider.requests) == 3
    finally:
        await model.async_client.close()
        if close := getattr(model.client, "close", None):
            close()


@pytest.mark.parametrize(
    ("factory", "name", "limit"),
    [
        ("SILICONFLOW", "BAAI/bge-large-zh-v1.5", 256),
        ("SILICONFLOW", "BAAI/bge-large-en-v1.5", 256),
        ("SILICONFLOW", "BAAI/bge-m3", 4096),
        ("SILICONFLOW", "Pro/BAAI/bge-m3", 4096),
        ("SILICONFLOW", "other/bge-m3", 4100),
        ("GiteeAI", "BAAI/bge-m3", 4100),
    ],
)
def test_registered_siliconflow_embedding_limits(usage_provider: Any, factory: str, name: str, limit: int) -> None:
    model = EmbeddingModel[factory]("local-key", name, usage_provider.url)
    usage_provider.reply = {"data": [{"index": 0, "embedding": [1, 2]}], "usage": {"total_tokens": 7}}
    text = " token" * 4100
    assert model.encode_queries(text)[1] == 7
    assert model.encode([" "])[1] == 7
    assert model.encode([" token" * limit])[1] == 7
    assert [body["input"] for _, _, body in usage_provider.requests] == [[" token" * limit], [" "], [" token" * limit]]
    assert all(body["model"] == name and ok for _, ok, body in usage_provider.requests)


async def test_anthropic_message_snapshot(usage_provider: Any) -> None:
    model_id = "claude-sonnet-4-5-20250929"
    model = ChatModel["Anthropic"]("local-key", model_id, usage_provider.url, provider="Anthropic", max_retries=0)
    usage_provider.reply = {
        "id": "msg-answer",
        "model": model_id,
        "role": "assistant",
        "type": "message",
        "content": [{"type": "text", "text": "answer"}],
        "usage": {"input_tokens": 3, "output_tokens": 5},
        "stop_reason": "end_turn",
    }
    answer, total = await model.async_chat("policy", [{"role": "user", "content": "usage"}], {"max_tokens": 128})
    ((path, authenticated, body),) = usage_provider.requests
    assert path == "/private/v1/messages" and authenticated and not body.get("stream")
    assert (answer, total, total.prompt, total.completion, total.calls) == ("answer", 8, 3, 5, 1)


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({}, (0, 0, 0, 0)),
        ({"total_token_count": 0}, (0, 0, 0, 1)),
        ({"tool_use_prompt_token_count": 5, "thoughts_token_count": 1}, (6, 5, 1, 1)),
        ({"tool_use_prompt_token_count": 5, "prompt_token_count": 10, "candidates_token_count": 4, "thoughts_token_count": 1, "total_token_count": 21}, (21, 0, 0, 1)),
    ],
)
def test_native_gemini_usage_is_separate_from_normalized_usage(metadata: dict[str, int], expected: tuple[int, int, int, int]) -> None:
    tokens = chat_tokens_from_response({"usage_metadata": metadata})
    assert (tokens, tokens.prompt, tokens.completion, tokens.calls) == expected
    normalized = chat_tokens_from_response({"usage": {"prompt_tokens": 2, "completion_tokens": 3, "thoughts_token_count": 1}, "usage_metadata": metadata})
    assert (normalized, normalized.prompt, normalized.completion, normalized.calls) == (5, 2, 3, 1)
