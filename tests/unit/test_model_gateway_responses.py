"""``/v1/responses``: OpenAI's Responses API, relayed to the services that offer it."""

import json
from typing import Any

import httpx
import pytest

from api.model_gateway.catalog import ANTHROPIC, ModelUnavailable, UpstreamTarget, chat_endpoints, upstream_from_config
from api.model_gateway.store import ResolvedModel
from api.model_gateway.usage import ResponsesUsageTap, responses_usage_from_payload
from tests.unit.test_model_gateway_relay import _SSE, AUTH, Chunks, Gateway, _completion

MODEL_ID = "9" * 32
RESPONSES = "/v1/responses"
_USAGE = {"input_tokens": 51, "input_tokens_details": {"cached_tokens": 40}, "output_tokens": 2, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 53}
_ANSWER = {
    "id": "resp_1",
    "object": "response",
    "status": "completed",
    "model": "qwen-upstream",
    "output": [{"type": "message", "id": "msg_1", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "pong", "annotations": []}]}],
    "usage": _USAGE,
}
_REQUEST: dict[str, Any] = {
    "model": "responses-default",
    "instructions": "be brief",
    "input": [{"role": "user", "content": [{"type": "input_text", "text": "what is this?"}, {"type": "input_image", "image_url": "data:image/png;base64,iVBORw0KGgo="}]}],
    "tools": [{"type": "function", "name": "lookup", "parameters": {"type": "object", "properties": {}}}],
    "reasoning": {"effort": "low"},
    "user": "job-7",
}


def _event(kind: str, **fields: Any) -> bytes:
    # DashScope writes the field names without a space and adds a comment line; both are valid SSE.
    return f"id:1\nevent:{kind}\n:HTTP_STATUS/200\ndata:{json.dumps({'type': kind, **fields})}\n\n".encode()


_STREAM = [
    _event("response.created", response={**_ANSWER, "status": "in_progress", "output": [], "usage": None}),
    _event("response.output_text.delta", delta="pong", output_index=0, content_index=0),
    _event("response.completed", response=_ANSWER),
]


def _serving(gateway: Gateway, name: str = "responses-default", model_id: str = MODEL_ID, host: str = "responses.test", **target: Any) -> ResolvedModel:
    upstream = UpstreamTarget(model_id, "Tongyi-Qianwen", "qwen-upstream", f"https://{host}/v1", "upstream-key", **{"responses": True, **target})
    resolved = ResolvedModel(model_id, name, "chat", upstream)
    gateway.store.models[name] = resolved
    caller = gateway.store.caller
    gateway.store.caller = caller.__class__(**{**{field: getattr(caller, field) for field in caller.__dataclass_fields__}, "allowed_model_ids": caller.allowed_model_ids | {model_id}})
    return resolved


def _config(factory: str, base_url: str = "") -> dict[str, str]:
    return {"llm_factory": factory, "api_base": base_url, "llm_name": "served-model", "api_key": "upstream-key"}


def test_the_responses_url_is_next_to_chat_completions_on_the_same_root():
    openai = upstream_from_config(_config("OpenAI"), MODEL_ID, "chat")
    tongyi = upstream_from_config(_config("Tongyi-Qianwen"), MODEL_ID, "chat")
    self_hosted = upstream_from_config(_config("VLLM", "http://models.internal:8000"), MODEL_ID, "chat")
    hosted = upstream_from_config(_config("DeepSeek"), MODEL_ID, "chat")

    assert (openai.responses, openai.endpoint_url("responses")) == (True, "https://api.openai.com/v1/responses")
    assert (tongyi.responses, tongyi.endpoint_url("responses")) == (True, "https://dashscope.aliyuncs.com/compatible-mode/v1/responses")
    assert (self_hosted.responses, self_hosted.endpoint_url("responses")) == (True, "http://models.internal:8000/v1/responses")
    # A hosted provider is enabled once its service is known to offer the API.
    assert hosted.responses is False
    assert chat_endpoints("OpenAI") == ("chat.completions", "messages", "responses")
    assert (chat_endpoints("DeepSeek"), chat_endpoints("Anthropic"), chat_endpoints("Gemini")) == (("chat.completions", "messages"), ("messages",), ())
    with pytest.raises(ModelUnavailable):
        upstream_from_config(_config("OpenAI"), MODEL_ID, "responses")


def test_a_responses_request_is_relayed_as_it_is_and_logged_with_its_usage():
    gateway = Gateway(lambda request: httpx.Response(200, json=_ANSWER))
    _serving(gateway)

    response = gateway.call("POST", RESPONSES, headers=AUTH, json=_REQUEST)

    sent = gateway.upstream_requests[0]
    assert (str(sent.url), sent.headers["authorization"]) == ("https://responses.test/v1/responses", "Bearer upstream-key")
    # Typed input items, images, tools and reasoning settings are the upstream's to read.
    assert gateway.upstream_json() == {**_REQUEST, "model": "qwen-upstream"}
    assert (response.status_code, response.json()) == (200, _ANSWER)
    entry = gateway.only_record()
    assert (entry.endpoint, entry.model, entry.upstream_model_name, entry.end_user, entry.status_code) == ("responses", "responses-default", "qwen-upstream", "job-7", 200)
    assert (entry.usage.prompt_tokens, entry.usage.completion_tokens, entry.usage.total_tokens, entry.usage.cache_read_tokens, entry.usage.source) == (51, 2, 53, 40, "reported")


def test_a_responses_stream_passes_through_and_ends_on_its_final_event():
    gateway = Gateway(lambda request: httpx.Response(200, headers=_SSE, stream=Chunks(_STREAM)))
    _serving(gateway)

    response = gateway.call("POST", RESPONSES, headers=AUTH, json={**_REQUEST, "stream": True})

    assert response.content == b"".join(_STREAM)
    # ``stream_options`` belongs to chat completions; the Responses stream reports usage by itself.
    assert "stream_options" not in gateway.upstream_json()
    entry = gateway.only_record()
    assert (entry.stream, entry.status_code, entry.error_type, entry.usage.total_tokens, entry.usage.cache_read_tokens) == (True, 200, None, 53, 40)
    assert entry.first_token_ms is not None


def test_models_whose_service_has_no_responses_api_are_refused_without_a_call():
    gateway = Gateway(_completion)
    _serving(gateway, name="claude-default", model_id="8" * 32, dialect=ANTHROPIC, responses=False)

    plain = gateway.call("POST", RESPONSES, headers=AUTH, json={"model": "chat-default", "input": "hi"})
    claude = gateway.call("POST", RESPONSES, headers=AUTH, json={"model": "claude-default", "input": "hi"})
    embedding = gateway.call("POST", RESPONSES, headers=AUTH, json={"model": "embed-default", "input": "hi"})

    assert [(answer.status_code, answer.json()["error"]["code"]) for answer in (plain, claude, embedding)] == [(400, "model_endpoint_mismatch")] * 3
    assert "Responses API" in plain.json()["error"]["message"]
    assert gateway.upstream_requests == []


def test_a_server_without_the_api_is_passed_over_and_not_rested():
    """Self-hosted servers are tried; one that answers 404 does not count as a failing deployment."""
    other_id = "7" * 32

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "old.test":
            return httpx.Response(404, json={"detail": "Not Found"})
        return httpx.Response(200, json=_ANSWER)

    gateway = Gateway(handler)
    old = _serving(gateway, host="old.test")
    new = ResolvedModel(other_id, "responses-default", "chat", UpstreamTarget(other_id, "VLLM", "qwen-upstream", "https://new.test/v1", "upstream-key", responses=True), order=2)
    gateway.store.models["responses-default"] = [ResolvedModel(old.model_id, old.name, "chat", old.upstream, order=1), new]

    first = gateway.call("POST", RESPONSES, headers=AUTH, json=_REQUEST)
    second = gateway.call("POST", RESPONSES, headers=AUTH, json=_REQUEST)

    assert (first.status_code, second.status_code) == (200, 200)
    # Not resting: the second request tries the first-choice deployment again.
    assert [request.url.host for request in gateway.upstream_requests] == ["old.test", "new.test", "old.test", "new.test"]
    assert [attempt.status_code for attempt in gateway.store.records[0].attempts] == [404, 200]


def test_an_upstream_rejection_is_relayed_and_a_lone_missing_endpoint_is_the_servers_own_answer():
    rejecting = Gateway(lambda request: httpx.Response(400, json={"error": {"message": "Unsupported parameter: 'reasoning.effort'", "type": "invalid_request_error", "code": "unsupported_parameter"}}))
    _serving(rejecting)
    missing = Gateway(lambda request: httpx.Response(404, json={"detail": "Not Found"}))
    _serving(missing)

    rejected = rejecting.call("POST", RESPONSES, headers=AUTH, json=_REQUEST)
    absent = missing.call("POST", RESPONSES, headers=AUTH, json=_REQUEST)

    assert (rejected.status_code, rejected.json()["error"]["code"], rejecting.only_record().error_code) == (400, "unsupported_parameter", "unsupported_parameter")
    assert (absent.status_code, absent.json()) == (404, {"detail": "Not Found"})


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"usage": _USAGE}, (51, 2, 53, 40)),
        ({"usage": {"input_tokens": 5, "output_tokens": 1, "total_tokens": 6}}, (5, 1, 6, None)),
        ({"usage": None}, (None, None, None, None)),
        ({"usage": {"prompt_tokens": 5}}, (None, None, None, None)),
        (None, (None, None, None, None)),
    ],
)
def test_responses_usage_is_read_from_its_own_field_names(payload, expected):
    usage = responses_usage_from_payload(payload)

    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens, usage.cache_read_tokens) == expected


@pytest.mark.parametrize("size", [1, 9, 128, 8192])
@pytest.mark.parametrize("final", ["response.completed", "response.incomplete", "response.failed"])
def test_the_responses_tap_forwards_every_byte_and_stops_on_any_final_event(size, final):
    stream = b"".join([*_STREAM[:2], _event(final, response=_ANSWER)])
    tap = ResponsesUsageTap()

    forwarded = b"".join(tap.feed(stream[index : index + size]) for index in range(0, len(stream), size)) + tap.flush()

    assert forwarded == stream and tap.finished
    assert (tap.usage.total_tokens, tap.usage.cache_read_tokens) == (53, 40)


def test_a_stream_that_never_reaches_its_final_event_has_no_usage():
    tap = ResponsesUsageTap()

    tap.feed(b"".join(_STREAM[:2]))

    assert not tap.finished and tap.usage.source == "unavailable"
