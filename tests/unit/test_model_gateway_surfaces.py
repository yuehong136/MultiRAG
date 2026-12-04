"""A caller is served on the upstream API that speaks its protocol, when the service has one."""

import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from api.model_gateway.catalog import ANTHROPIC, UpstreamTarget, upstream_from_config
from api.model_gateway.relay import _as_context_overflow, _output_limit
from tests.support.model_gateway_clients import CALLER_KEY, Recorder, gateway_app

AUTH = {"authorization": f"Bearer {CALLER_KEY}"}
CHAT_ROOT = "http://upstream.test/compatible-mode/v1"
MESSAGES_ROOT = "http://upstream.test/apps/anthropic"
_REQUEST = {
    "model": "qwen-plus",
    "max_tokens": 32000,
    "thinking": {"type": "adaptive"},
    "output_config": {"effort": "high"},
    "context_management": {"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]},
    "system": [{"type": "text", "text": "You are a coding agent.", "cache_control": {"type": "ephemeral"}}],
    "messages": [{"role": "user", "content": "hello"}],
}
_MESSAGE = {"id": "msg_upstream", "type": "message", "role": "assistant", "model": "qwen-upstream", "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn", "stop_sequence": None}
_COMPLETION = {
    "id": "c1",
    "model": "qwen-upstream",
    "choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 14, "completion_tokens": 2, "total_tokens": 16},
}


def _target(name: str, model_type: str) -> UpstreamTarget:
    return UpstreamTarget("a" * 32, "Tongyi-Qianwen", "qwen-upstream", CHAT_ROOT, "upstream-key", responses=True, messages_root=MESSAGES_ROOT)


class Service:
    """A model service with a chat completions API and, unless ``messages_status`` says otherwise, a Messages API."""

    def __init__(self, *, messages_status: int = 200, output_limit: int | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._messages_status, self._output_limit = messages_status, output_limit

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        native = request.url.path == "/apps/anthropic/v1/messages"
        if native and self._messages_status != 200:
            return httpx.Response(self._messages_status, json={"error": {"message": "No static resource apps/anthropic/v1/messages."}})
        if self._output_limit is not None and body["max_tokens"] > self._output_limit:
            message = f"<400> InternalError.Algo.InvalidParameter: Range of max_tokens should be [1, {self._output_limit}]"
            if native:
                # DashScope's Messages API refuses with HTTP 400 and an SSE event, as recorded from the live service.
                return httpx.Response(
                    400, headers={"content-type": "text/event-stream"}, text="event:error\ndata:" + json.dumps({"code": "InvalidParameter", "message": message, "request_id": "r-1"}) + "\n\n"
                )
            return httpx.Response(400, json={"error": {"message": message, "type": "invalid_request_error"}})
        if native:
            return httpx.Response(200, json=_MESSAGE | {"usage": {"input_tokens": 9, "output_tokens": 2, "cache_read_input_tokens": 5, "cache_creation_input_tokens": 0}})
        return httpx.Response(200, json=_COMPLETION)

    @property
    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]

    def body(self, index: int = -1) -> dict[str, Any]:
        return json.loads(self.requests[index].content)


def _gateway(service: Service) -> tuple[TestClient, Recorder]:
    recorder = Recorder()
    return TestClient(gateway_app(recorder, httpx.MockTransport(service), _target)), recorder


def test_a_messages_request_goes_to_the_services_own_messages_api_as_it_is() -> None:
    service = Service()
    client, recorder = _gateway(service)

    with client:
        answer = client.post("/v1/messages?beta=true", headers=AUTH | {"anthropic-version": "2023-06-01", "anthropic-beta": "context-management-2025-06-27"}, json=_REQUEST)

    assert answer.status_code == 200 and answer.json()["id"] == "msg_upstream"
    (request,) = service.requests
    assert str(request.url) == f"{MESSAGES_ROOT}/v1/messages"
    # Thinking, cache marks and context management are the service's to honour; nothing is rebuilt.
    assert service.body() == _REQUEST | {"model": "qwen-upstream"}
    assert request.headers["x-api-key"] == "upstream-key" and "authorization" not in request.headers
    assert (request.headers["anthropic-version"], request.headers["anthropic-beta"]) == ("2023-06-01", "context-management-2025-06-27")
    (entry,) = recorder.records
    assert (entry.endpoint, entry.status_code, entry.usage.prompt_tokens, entry.usage.cache_read_tokens, entry.usage.completion_tokens) == ("messages", 200, 14, 5, 2)


def test_a_chat_completion_for_the_same_model_stays_on_chat_completions() -> None:
    service = Service()
    client, _recorder = _gateway(service)

    with client:
        answer = client.post("/v1/chat/completions", headers=AUTH, json={"model": "qwen-plus", "messages": [{"role": "user", "content": "hello"}]})

    assert answer.status_code == 200 and service.paths == ["/compatible-mode/v1/chat/completions"]
    assert service.requests[0].headers["authorization"] == "Bearer upstream-key"


@pytest.mark.parametrize("status", [404, 405])
def test_a_service_without_the_messages_api_is_asked_over_chat_completions_from_then_on(status: int) -> None:
    service = Service(messages_status=status)
    client, recorder = _gateway(service)

    with client:
        first = client.post("/v1/messages", headers=AUTH, json=_REQUEST)
        second = client.post("/v1/messages", headers=AUTH, json=_REQUEST)

    assert service.paths == ["/apps/anthropic/v1/messages", "/compatible-mode/v1/chat/completions", "/compatible-mode/v1/chat/completions"]
    for answer in (first, second):
        assert answer.status_code == 200 and answer.json()["content"] == [{"type": "text", "text": "hi"}] and answer.json()["id"].startswith("msg_")
    # The detour is not a failed call of the deployment.
    assert [(entry.status_code, len(entry.attempts)) for entry in recorder.records] == [(200, 1), (200, 1)]


@pytest.mark.parametrize("messages_status", [200, 404], ids=["messages-api", "chat-completions"])
def test_a_refused_output_limit_is_cut_to_what_the_service_names_and_remembered(messages_status: int) -> None:
    service = Service(messages_status=messages_status, output_limit=65536)
    client, _recorder = _gateway(service)

    with client:
        answers = [client.post("/v1/messages", headers=AUTH, json=_REQUEST | {"max_tokens": 128000}) for _ in range(2)]
        small = client.post("/v1/messages", headers=AUTH, json=_REQUEST | {"max_tokens": 1000})

    assert [answer.status_code for answer in (*answers, small)] == [200, 200, 200]
    limits = [json.loads(request.content)["max_tokens"] for request in service.requests if request.url.path != "/apps/anthropic/v1/messages" or messages_status == 200]
    assert limits == [128000, 65536, 65536, 1000]


def test_a_refusal_that_names_no_limit_is_relayed() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": "messages: at least one message is required"}})

    recorder = Recorder()
    with TestClient(gateway_app(recorder, httpx.MockTransport(refuse), _target)) as client:
        answer = client.post("/v1/messages", headers=AUTH, json=_REQUEST)

    assert answer.status_code == 400 and answer.json()["error"]["message"] == "messages: at least one message is required"
    assert [(entry.status_code, entry.error_code) for entry in recorder.records] == [(400, "invalid_request_error")]


def test_a_messages_service_that_refuses_in_its_own_shape_is_answered_in_anthropics() -> None:
    """DashScope's Messages API puts a bare code and message into an SSE event; Claude Code printed that text as it came."""

    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, headers={"content-type": "text/event-stream"}, text='event:error\ndata:{"code":"InvalidParameter","message":"Model not exist.","request_id":"r-1"}\n\n')

    recorder = Recorder()
    with TestClient(gateway_app(recorder, httpx.MockTransport(refuse), _target)) as client:
        answer = client.post("/v1/messages", headers=AUTH, json=_REQUEST)

    assert answer.status_code == 400 and answer.headers["content-type"] == "application/json"
    assert answer.json() == {"type": "error", "error": {"type": "invalid_request_error", "message": "Model not exist."}, "request_id": answer.headers["x-request-id"]}


@pytest.mark.parametrize(
    ("message", "limit"),
    [
        ("<400> InternalError.Algo.InvalidParameter: Range of max_tokens should be [1, 65536]", 65536),
        ("Invalid max_tokens value, the valid range of max_tokens is [1, 8192]", 8192),
        ("max_tokens is too large: 128000. This model supports at most 16384 completion tokens, whereas you provided 128000.", 16384),
        ("max_tokens: 128000 > 64000, which is the maximum allowed number of output tokens for this model", 64000),
        ("max_completion_tokens must be less than or equal to 32768", 32768),
        ("This model's maximum context length is 131072 tokens. However, you requested 140211 tokens (108211 in the messages, 32000 in the completion).", None),
        ("<400> InternalError.Algo.InvalidParameter: Range of input length should be [1, 129024]", None),
        ("Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead.", None),
    ],
)
def test_the_output_limit_a_refusal_names(message: str, limit: int | None) -> None:
    assert _output_limit({"message": message}) == limit


def test_only_input_too_long_refusals_get_the_context_code() -> None:
    def relabelled(message: str, code: str = "invalid_parameter_error") -> str | None:
        raw = _as_context_overflow(json.dumps({"error": {"message": message, "code": code}}).encode())
        return json.loads(raw)["error"]["code"] if raw is not None else None

    assert relabelled("<400> InternalError.Algo.InvalidParameter: Range of input length should be [1, 129024]") == "context_length_exceeded"
    assert relabelled("This model's maximum context length is 131072 tokens.", "invalid_request_error") == "context_length_exceeded"
    # llama.cpp's server, which LM Studio and others are built on.
    assert relabelled("the request exceeds the available context size, try increasing it", "exceed_context_size_error") == "context_length_exceeded"
    assert relabelled("Range of max_tokens should be [1, 65536]") is None
    assert relabelled("The model `qwen-none` does not exist.") is None
    assert relabelled("This model's maximum context length is 131072 tokens.", "context_length_exceeded") is None


def test_dashscope_registrations_have_a_messages_surface_on_alibabas_own_hosts() -> None:
    def target(base_url: str, model_type: str = "chat") -> UpstreamTarget:
        return upstream_from_config({"llm_factory": "Tongyi-Qianwen", "llm_name": "qwen-plus", "api_base": base_url, "api_key": "k"}, "a" * 32, model_type)

    assert target("").messages_root == "https://dashscope.aliyuncs.com/apps/anthropic"
    assert target("https://dashscope-intl.aliyuncs.com/compatible-mode/v1").messages_root == "https://dashscope-intl.aliyuncs.com/apps/anthropic"
    assert target("https://dashscope.aliyuncs.com/api/v1").messages_root == "https://dashscope.aliyuncs.com/apps/anthropic"
    # A private proxy in front of the compatible API is not known to carry the Messages API.
    assert target("https://llm-proxy.example.com/compatible-mode/v1").messages_root == ""
    assert target("", "embedding").messages_root == ""

    surface = target("").messages_surface()
    assert surface is not None and surface.dialect == ANTHROPIC and surface.endpoint_url("chat") == "https://dashscope.aliyuncs.com/apps/anthropic/v1/messages"
    assert surface.credential_headers() == {"x-api-key": "k"} and surface.messages_surface() is None


def test_other_providers_have_no_messages_surface_until_checked_against_their_service() -> None:
    for factory in ("DeepSeek", "Moonshot", "ZHIPU-AI", "VLLM", "OpenAI"):
        config = {"llm_factory": factory, "llm_name": "m", "api_base": "http://host.test/v1", "api_key": "k"}
        assert upstream_from_config(config, "a" * 32, "chat").messages_surface() is None
    anthropic = upstream_from_config({"llm_factory": "Anthropic", "llm_name": "claude-x", "api_base": "", "api_key": "k"}, "a" * 32, "chat")
    assert anthropic.dialect == ANTHROPIC and anthropic.messages_surface() is None
