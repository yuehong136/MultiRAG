"""``/v1/responses``: OpenAI's Responses API, relayed to the services that offer it."""

import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from api.model_gateway import open_responses
from api.model_gateway.catalog import ANTHROPIC, ModelUnavailable, UpstreamTarget, chat_endpoints, upstream_from_config
from api.model_gateway.store import ResolvedModel
from api.model_gateway.usage import ResponsesUsageTap, responses_usage_from_payload
from tests.unit.test_model_gateway_relay import _SSE, AUTH, Chunks, Gateway, _completion

MODEL_ID = "9" * 32
RESPONSES = "/v1/responses"
_USAGE = {"input_tokens": 51, "input_tokens_details": {"cached_tokens": 40}, "output_tokens": 2, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 53}
_TOOL = {"type": "function", "name": "lookup", "parameters": {"type": "object", "properties": {}}}
# What a service leaves nothing out of: every field the Open Responses specification requires.
_ANSWER: dict[str, Any] = {
    "id": "resp_1",
    "object": "response",
    "created_at": 1700000000,
    "completed_at": 1700000001,
    "status": "completed",
    "incomplete_details": None,
    "model": "qwen-upstream",
    "previous_response_id": None,
    "instructions": "be brief",
    "output": [{"type": "message", "id": "msg_1", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "pong", "annotations": []}]}],
    "error": None,
    "tools": [{**_TOOL, "description": "Looks a thing up.", "strict": True}],
    "tool_choice": "auto",
    "truncation": "disabled",
    "parallel_tool_calls": True,
    "text": {"format": {"type": "text"}},
    "top_p": 0.8,
    "presence_penalty": 0,
    "frequency_penalty": 0,
    "top_logprobs": 0,
    "temperature": 0.7,
    "reasoning": {"effort": "low", "summary": None},
    "usage": _USAGE,
    "max_output_tokens": None,
    "max_tool_calls": None,
    "store": True,
    "background": False,
    "service_tier": "default",
    "metadata": {},
    "safety_identifier": None,
    "prompt_cache_key": None,
}
# What DashScope leaves out of it (measured with qwen3.5-flash on 2026-12-03), and ``strict`` on each tool.
_LEFT_OUT = ("incomplete_details", "previous_response_id", "instructions", "error", "truncation", "reasoning", "max_output_tokens", "max_tool_calls", "safety_identifier", "prompt_cache_key")
_SPARSE: dict[str, Any] = {**{name: value for name, value in _ANSWER.items() if name not in _LEFT_OUT}, "tools": [_TOOL], "tool_usage": {}}
_REQUEST: dict[str, Any] = {
    "model": "responses-default",
    "instructions": "be brief",
    "input": [{"role": "user", "content": [{"type": "input_text", "text": "what is this?"}, {"type": "input_image", "image_url": "data:image/png;base64,iVBORw0KGgo="}]}],
    "tools": [_TOOL],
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
    tongyi = upstream_from_config({**_config("Tongyi-Qianwen"), "llm_name": "qwen3.5-flash"}, MODEL_ID, "chat")
    self_hosted = upstream_from_config(_config("VLLM", "http://models.internal:8000"), MODEL_ID, "chat")
    hosted = upstream_from_config(_config("DeepSeek"), MODEL_ID, "chat")

    assert (openai.responses, openai.endpoint_url("responses")) == (True, "https://api.openai.com/v1/responses")
    assert (tongyi.responses, tongyi.endpoint_url("responses")) == (True, "https://dashscope.aliyuncs.com/compatible-mode/v1/responses")
    assert (self_hosted.responses, self_hosted.endpoint_url("responses")) == (True, "http://models.internal:8000/v1/responses")
    # A hosted provider is relayed to once its service is known to offer the API; until then its models are
    # served on the endpoint through the bridge (see test_model_gateway_responses_bridge.py).
    assert hosted.responses is False
    assert chat_endpoints("OpenAI") == chat_endpoints("DeepSeek") == ("chat.completions", "messages", "responses")
    assert (chat_endpoints("Anthropic"), chat_endpoints("Gemini")) == (("messages",), ())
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


def test_models_that_are_not_openai_protocol_chat_models_are_refused_without_a_call():
    gateway = Gateway(_completion)
    _serving(gateway, name="claude-default", model_id="8" * 32, dialect=ANTHROPIC, responses=False)

    claude = gateway.call("POST", RESPONSES, headers=AUTH, json={"model": "claude-default", "input": "hi"})
    embedding = gateway.call("POST", RESPONSES, headers=AUTH, json={"model": "embed-default", "input": "hi"})

    assert [(answer.status_code, answer.json()["error"]["code"]) for answer in (claude, embedding)] == [(400, "model_endpoint_mismatch")] * 2
    assert "/v1/messages" in claude.json()["error"]["message"]
    assert gateway.upstream_requests == []


def test_a_server_without_the_api_answers_over_chat_completions_and_is_not_rested():
    """Self-hosted servers are tried; one that answers 404 has no Responses API, which is no fault of the deployment."""
    other_id = "7" * 32

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "old.test":
            return httpx.Response(404, json={"detail": "Not Found"}) if request.url.path.endswith("/responses") else _completion(request)
        return httpx.Response(200, json=_ANSWER)

    gateway = Gateway(handler)
    old = _serving(gateway, host="old.test")
    new = ResolvedModel(other_id, "responses-default", "chat", UpstreamTarget(other_id, "VLLM", "qwen-upstream", "https://new.test/v1", "upstream-key", responses=True), order=2)
    gateway.store.models["responses-default"] = [ResolvedModel(old.model_id, old.name, "chat", old.upstream, order=1), new]

    with TestClient(gateway.app) as client:
        first = client.post(RESPONSES, headers=AUTH, json=_REQUEST)
        second = client.post(RESPONSES, headers=AUTH, json=_REQUEST)

    assert (first.status_code, second.status_code) == (200, 200)
    # The first-choice deployment answers the first request itself, as a chat completion turned back into a response.
    assert first.json()["output"][0]["content"][0]["text"] == "hi" and second.json() == _ANSWER
    # Known to be without the API from then on, it comes after the deployment that has it; it never rested.
    assert [(request.url.host, request.url.path) for request in gateway.upstream_requests] == [("old.test", "/v1/responses"), ("old.test", "/v1/chat/completions"), ("new.test", "/v1/responses")]
    assert [[attempt.status_code for attempt in entry.attempts] for entry in gateway.store.records] == [[200], [200]]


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


# -- the response object, as the Open Responses specification has it --------------------------------------------------


def test_a_response_with_fields_left_out_is_completed_from_the_request():
    gateway = Gateway(lambda request: httpx.Response(200, json=_SPARSE))
    _serving(gateway)

    response = gateway.call("POST", RESPONSES, headers=AUTH, json={**_REQUEST, "max_output_tokens": 900, "prompt_cache_key": "thread-7", "truncation": "auto"})

    answer = response.json()
    # What the request states comes back as stated; what nobody stated is the specification's "none".
    assert {name: answer[name] for name in _LEFT_OUT} == {
        "incomplete_details": None,
        "previous_response_id": None,
        "instructions": "be brief",
        "error": None,
        "truncation": "auto",
        "reasoning": {"effort": "low", "summary": None},
        "max_output_tokens": 900,
        "max_tool_calls": None,
        "safety_identifier": None,
        "prompt_cache_key": "thread-7",
    }
    assert answer["tools"] == [{**_TOOL, "description": None, "strict": None}]
    # Nothing the service sent is changed, its own additions included.
    assert {name: answer[name] for name in _SPARSE if name != "tools"} == {name: value for name, value in _SPARSE.items() if name != "tools"}
    assert gateway.only_record().usage.total_tokens == 53


def test_a_stream_gets_its_response_objects_completed_and_every_other_event_as_it_came():
    events = [
        _event("response.created", response={**_SPARSE, "status": "in_progress", "output": [], "usage": None}),
        _event("response.output_text.delta", delta="pong", output_index=0, content_index=0),
        _event("response.completed", response=_SPARSE),
    ]
    gateway = Gateway(lambda request: httpx.Response(200, headers=_SSE, stream=Chunks(events)))
    _serving(gateway)

    response = gateway.call("POST", RESPONSES, headers=AUTH, json={**_REQUEST, "stream": True})

    created, delta, completed = response.content.split(b"\n\n")[:3]
    assert delta + b"\n\n" == events[1]
    for block, status in ((created, "in_progress"), (completed, "completed")):
        lines = block.split(b"\n")
        # The event's own fields stay; its data is one line again.
        assert lines[:3] == [b"id:1", b"event:response." + (b"created" if status == "in_progress" else b"completed"), b":HTTP_STATUS/200"] and len(lines) == 4
        carried = json.loads(lines[3].removeprefix(b"data: "))["response"]
        assert (carried["status"], carried["instructions"], carried["error"], carried["reasoning"], carried["tools"][0]["strict"]) == (
            status,
            "be brief",
            None,
            {"effort": "low", "summary": None},
            None,
        )
    entry = gateway.only_record()
    assert (entry.status_code, entry.usage.total_tokens, entry.usage.cache_read_tokens) == (200, 53, 40)


def test_completing_adds_only_what_is_missing_and_takes_only_what_the_request_may_state():
    request = {"instructions": ["not", "a", "string"], "top_logprobs": True, "temperature": 0.2, "metadata": {"team": "ops"}, "text": {"verbosity": "low"}, "tools": [{"type": "web_search"}]}
    response: dict[str, Any] = {"id": "resp_1", "object": "response", "status": "in_progress", "output": [], "temperature": 1.5, "tool_choice": "none"}

    assert open_responses.complete(response, request) is True

    # A value of the wrong type is not repeated, and one the service gave stands.
    assert (response["instructions"], response["top_logprobs"], response["temperature"], response["tool_choice"]) == (None, 0, 1.5, "none")
    assert (response["metadata"], response["text"], response["tools"]) == ({"team": "ops"}, {"format": {"type": "text"}}, [{"type": "web_search"}])
    assert (response["usage"], response["completed_at"], response["reasoning"], response["store"], response["background"]) == (None, None, None, True, False)
    # The request is not shared with the answer, and a complete answer is left alone.
    response["metadata"]["team"] = "changed"
    assert request["metadata"] == {"team": "ops"}
    assert open_responses.complete(response, request) is False
    assert open_responses.complete(dict(_ANSWER), _REQUEST) is False


# -- shortening a conversation: POST /responses/compact --------------------------------------------------------------

_COMPACTED = {
    "id": "resp_c1",
    "object": "response.compaction",
    "created_at": 1700000002,
    "output": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "launch on Tuesday"}]}, {"type": "compaction", "id": "cmp_1", "encrypted_content": "gAAAA-opaque"}],
    "usage": _USAGE,
}
_COMPACT_REQUEST = {"model": "responses-default", "input": [{"type": "message", "role": "user", "content": "We agreed to launch on Tuesday."}], "prompt_cache_key": "thread-7"}


@pytest.mark.parametrize("path", ["/v1/responses/compact", "/codex/v1/responses/compact"])
def test_a_compact_request_goes_to_the_services_own_compact_endpoint_and_comes_back_as_it_is(path):
    gateway = Gateway(lambda request: httpx.Response(200, json=_COMPACTED))
    _serving(gateway)

    response = gateway.call("POST", path, headers=AUTH, json={**_COMPACT_REQUEST, "stream": True})

    assert str(gateway.upstream_requests[0].url) == "https://responses.test/v1/responses/compact"
    assert gateway.upstream_json()["model"] == "qwen-upstream"
    # A compacted conversation is not a response object: nothing is added to it.
    assert (response.status_code, response.json()) == (200, _COMPACTED)
    entry = gateway.only_record()
    assert (entry.endpoint, entry.stream, entry.status_code, entry.usage.total_tokens) == ("responses", False, 200, 53)


@pytest.mark.parametrize("status", [404, 405])
def test_a_service_without_the_compact_endpoint_is_said_to_have_none_and_is_not_rested(status):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/compact"):
            return httpx.Response(status, json={"code": "Method Not Allowed", "message": "Method 'POST' is not allowed for '/compatible-mode/v1/responses/compact'."})
        return httpx.Response(200, json=_ANSWER)

    gateway = Gateway(handler)
    _serving(gateway)

    refused = gateway.call("POST", "/v1/responses/compact", headers=AUTH, json=_COMPACT_REQUEST)
    answered = gateway.call("POST", RESPONSES, headers=AUTH, json=_REQUEST)

    error = refused.json()["error"]
    assert (refused.status_code, error["code"], error["param"], refused.headers["x-should-retry"]) == (400, "compaction_unavailable", "model", "false")
    assert "responses-default" in error["message"] and "/responses/compact" in error["message"]
    # The deployment itself is fine: the next request reaches it.
    assert answered.status_code == 200
    assert [(entry.status_code, entry.error_code) for entry in gateway.store.records] == [(400, "compaction_unavailable"), (200, None)]


def test_a_compact_request_without_a_model_is_refused_without_a_call():
    gateway = Gateway(lambda request: httpx.Response(200, json=_COMPACTED))
    _serving(gateway)

    response = gateway.call("POST", "/v1/responses/compact", headers=AUTH, json={"input": [{"type": "message", "role": "user", "content": "Compact this conversation."}]})

    assert (response.status_code, response.json()["error"]["code"], gateway.upstream_requests) == (400, "missing_model", [])


def test_a_final_event_without_a_response_object_still_ends_the_stream():
    """Nothing to complete and no usage to read, but the stream is over: a service that keeps the connection open is not waited for."""
    final = _event("response.completed")
    tap = ResponsesUsageTap(lambda response: True)

    assert tap.feed(final) == final
    assert tap.finished and tap.usage.source == "unavailable"


def test_searches_a_service_ran_for_the_model_are_counted_from_the_answers_items():
    """DashScope and OpenAI run the web search tool themselves, as Codex declares it; each search is an item of the answer."""
    searched = {
        **_ANSWER,
        "output": [
            {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": {"type": "search", "query": "latest python"}},
            {"type": "web_search_call", "id": "ws_2", "status": "completed", "action": {"type": "search", "query": "python release date"}},
            *_ANSWER["output"],
        ],
    }
    gateway = Gateway(lambda request: httpx.Response(200, json=searched))
    _serving(gateway)

    response = gateway.call("POST", RESPONSES, headers=AUTH, json={**_REQUEST, "tools": [{"type": "web_search", "external_web_access": False}]})

    # The tool goes to the service as the caller declared it, and the answer comes back as it is.
    assert gateway.upstream_json()["tools"] == [{"type": "web_search", "external_web_access": False}]
    assert response.json()["output"] == searched["output"]
    assert gateway.only_record().usage.details == {
        "input_tokens_details": {"cached_tokens": 40},
        "output_tokens_details": {"reasoning_tokens": 0},
        "web_search_requests": 2,
        # Run by the service, not by the gateway.
        "web_search_by": "service",
    }
    assert responses_usage_from_payload(_ANSWER).details == {"input_tokens_details": {"cached_tokens": 40}, "output_tokens_details": {"reasoning_tokens": 0}}


# -- a service that cannot run the web search tool --------------------------------------------------------------------

_SEARCH_TOOL = {"type": "web_search", "external_web_access": False}
# DashScope's words for a model outside thinking mode, measured with qwen-plus on 2026-12-03.
_NO_SEARCH = "<400> InternalError.Algo.InvalidParameter: Normal mode does not support web_extractor. Please set enable_thinking to true."
_AS_CODEX_ASKS: dict[str, Any] = {**_REQUEST, "tools": [_TOOL, _SEARCH_TOOL], "stream": True}


def _failing_at_once(message: str) -> list[bytes]:
    begun = {**_ANSWER, "status": "in_progress", "output": [], "usage": None}
    failed = {**_ANSWER, "status": "failed", "output": [], "usage": None, "error": {"message": message, "code": "InvalidParameter"}}
    return [_event("response.created", response=begun), _event("response.in_progress", response=begun), _event("response.failed", response=failed)]


def _without_search(seen: list[list[str]], refusal: Any) -> Any:
    """A service that answers a request declaring web search with ``refusal`` and any other request with the usual answer."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append([tool["type"] for tool in body.get("tools", [])])
        if "web_search" in seen[-1]:
            return refusal()
        return httpx.Response(200, headers=_SSE, stream=Chunks(_STREAM)) if body.get("stream") else httpx.Response(200, json=_ANSWER)

    return handler


def _asked(gateway: Gateway, *bodies: dict[str, Any]) -> list[httpx.Response]:
    """The answers to several requests of one running gateway: what it learns from one answer is there for the next."""
    with TestClient(gateway.app) as client:
        return [client.post(RESPONSES, headers=AUTH, json=body) for body in bodies]


def test_a_service_that_refuses_the_web_search_tool_as_its_stream_opens_is_asked_again_without_it():
    """Codex declares the tool in every request. The caller sees one answer, and nothing of the refused one."""
    seen: list[list[str]] = []
    gateway = Gateway(_without_search(seen, lambda: httpx.Response(200, headers=_SSE, stream=Chunks(_failing_at_once(_NO_SEARCH)))))
    _serving(gateway)

    first, second = _asked(gateway, _AS_CODEX_ASKS, _AS_CODEX_ASKS)

    assert (first.status_code, first.content) == (200, b"".join(_STREAM))
    assert second.content == b"".join(_STREAM)
    # Asked with the tool once, then without it; the next request is sent without it from the start.
    assert seen == [["function", "web_search"], ["function"], ["function"]]
    assert [(entry.status_code, entry.usage.total_tokens) for entry in gateway.store.records] == [(200, 53), (200, 53)]


def test_a_service_that_refuses_the_web_search_tool_with_a_status_is_asked_again_without_it():
    seen: list[list[str]] = []
    refusal = {"error": {"message": "Unsupported tool type: 'web_search'", "type": "invalid_request_error", "code": "invalid_parameter_error"}}
    gateway = Gateway(_without_search(seen, lambda: httpx.Response(400, json=refusal)))
    _serving(gateway)

    # Then the web search tool alone, named as the tool to use: without it the request has no tools and nothing to choose.
    answered, alone = _asked(gateway, {**_AS_CODEX_ASKS, "stream": False}, {**_REQUEST, "tools": [_SEARCH_TOOL], "tool_choice": {"type": "web_search"}})

    assert (answered.status_code, answered.json(), alone.status_code) == (200, _ANSWER, 200)
    assert seen == [["function", "web_search"], ["function"], []]
    assert "tool_choice" not in gateway.upstream_json()


def test_a_stream_that_fails_at_once_for_another_reason_is_relayed_and_the_tool_stays():
    failing = _failing_at_once("The model is overloaded. Try again later.")
    seen: list[list[str]] = []
    gateway = Gateway(_without_search(seen, lambda: httpx.Response(200, headers=_SSE, stream=Chunks(failing))))
    _serving(gateway)

    first, _second = _asked(gateway, _AS_CODEX_ASKS, _AS_CODEX_ASKS)

    # What was read ahead goes to the caller with the rest, byte for byte.
    assert first.content == b"".join(failing)
    assert seen == [["function", "web_search"], ["function", "web_search"]]


def test_a_service_that_runs_the_web_search_tool_keeps_it_and_its_stream_goes_through_whole():
    seen: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append([tool["type"] for tool in json.loads(request.content)["tools"]])
        return httpx.Response(200, headers=_SSE, stream=Chunks(_STREAM))

    gateway = Gateway(handler)
    _serving(gateway)

    answers = _asked(gateway, _AS_CODEX_ASKS, _AS_CODEX_ASKS)

    assert [answer.content for answer in answers] == [b"".join(_STREAM)] * 2
    assert seen == [["function", "web_search"]] * 2


def test_openai_runs_its_own_tool_and_is_not_asked_twice():
    seen: list[list[str]] = []
    gateway = Gateway(_without_search(seen, lambda: httpx.Response(200, headers=_SSE, stream=Chunks(_failing_at_once(_NO_SEARCH)))))
    openai = ResolvedModel(MODEL_ID, "responses-default", "chat", UpstreamTarget(MODEL_ID, "OpenAI", "gpt-upstream", "https://api.openai.test/v1", "upstream-key", responses=True))
    gateway.store.models["responses-default"] = openai
    caller = gateway.store.caller
    gateway.store.caller = caller.__class__(**{**{field: getattr(caller, field) for field in caller.__dataclass_fields__}, "allowed_model_ids": caller.allowed_model_ids | {MODEL_ID}})

    answer = gateway.call("POST", RESPONSES, headers=AUTH, json=_AS_CODEX_ASKS)

    assert answer.content == b"".join(_failing_at_once(_NO_SEARCH))
    assert seen == [["function", "web_search"]]
