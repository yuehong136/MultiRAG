"""Anthropic-protocol upstreams: Messages requests are relayed as they are, on ``/v1/messages`` only."""

import json
from decimal import Decimal as D
from typing import Any

import httpx
import pytest

from api.model_gateway.catalog import ANTHROPIC, UpstreamTarget, dialect_of, upstream_from_config
from api.model_gateway.health import HEALTHY, HealthTarget
from api.model_gateway.pricing import ModelPrice, Rates, price_from_entry
from api.model_gateway.store import ResolvedModel
from api.model_gateway.usage import AnthropicUsageTap, anthropic_usage
from tests.unit.test_model_gateway_health import _round
from tests.unit.test_model_gateway_relay import _SSE, AUTH, Chunks, Gateway, _completion

MODEL_ID = "e" * 32
MESSAGES = "/v1/messages"
_CACHED = {"type": "text", "text": "long instructions", "cache_control": {"type": "ephemeral"}}
_REQUEST: dict[str, Any] = {
    "model": "claude-default",
    "max_tokens": 64,
    "system": [_CACHED],
    "thinking": {"type": "enabled", "budget_tokens": 2000},
    "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 2}],
    "metadata": {"user_id": "u-7"},
    "messages": [{"role": "user", "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}}, {"type": "text", "text": "hi"}]}],
}
_ANSWER = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "claude-upstream",
    "content": [{"type": "thinking", "thinking": "hmm", "signature": "sig"}, {"type": "text", "text": "hello"}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 10, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 300, "output_tokens": 20},
}


def _event(kind: str, **fields: Any) -> bytes:
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **fields})}\n\n".encode()


_STREAM = [
    _event("message_start", message={"id": "msg_1", "usage": {"input_tokens": 10, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 300, "output_tokens": 1}}),
    _event("content_block_start", index=0, content_block={"type": "text", "text": ""}),
    _event("ping"),
    _event("content_block_delta", index=0, delta={"type": "text_delta", "text": "hello"}),
    _event("content_block_stop", index=0),
    _event("message_delta", delta={"stop_reason": "end_turn"}, usage={"output_tokens": 20}),
    _event("message_stop"),
]


def _native(gateway: Gateway, name: str = "claude-default", model_id: str = MODEL_ID, host: str = "anthropic.test") -> None:
    upstream = UpstreamTarget(model_id, "Anthropic", "claude-upstream", f"https://{host}", "upstream-key", dialect=ANTHROPIC)
    gateway.store.models[name] = ResolvedModel(model_id, name, "chat", upstream)
    caller = gateway.store.caller
    gateway.store.caller = caller.__class__(**{**{field: getattr(caller, field) for field in caller.__dataclass_fields__}, "allowed_model_ids": caller.allowed_model_ids | {model_id}})


@pytest.mark.parametrize(
    ("api_base", "root"),
    [
        ("", "https://api.anthropic.com"),
        ("https://api.anthropic.com/", "https://api.anthropic.com"),
        ("https://api.anthropic.com/v1", "https://api.anthropic.com"),
        ("https://open.bigmodel.cn/api/anthropic", "https://open.bigmodel.cn/api/anthropic"),
        ("https://relay.internal/anthropic/v1/", "https://relay.internal/anthropic"),
    ],
)
def test_the_messages_url_is_the_one_the_anthropic_driver_reaches(api_base, root):
    from core.llm import ChatModel

    driver = ChatModel["Anthropic"](key="upstream-key", model_name="claude-served", base_url=api_base, provider="Anthropic")
    target = upstream_from_config({"llm_factory": "Anthropic", "api_base": api_base, "llm_name": "claude-served", "api_key": "upstream-key"}, MODEL_ID, "chat")

    # The driver hands this root to LiteLLM, which appends /v1/messages for the anthropic/ prefix.
    assert (target.base_url, driver.base_url, driver.prefix) == (root, root, "anthropic/")
    assert target.endpoint_url("chat") == f"{root}/v1/messages"
    assert (target.dialect, dialect_of("Anthropic"), dialect_of("OpenAI"), dialect_of("Gemini")) == (ANTHROPIC, ANTHROPIC, "", "")
    assert target.credential_headers() == {"x-api-key": "upstream-key"}


def test_a_messages_request_is_relayed_to_an_anthropic_upstream_untouched():
    gateway = Gateway(lambda request: httpx.Response(200, json=_ANSWER))
    _native(gateway)

    response = gateway.call(
        "POST", MESSAGES, headers={"x-api-key": "caller-key", "anthropic-version": "2023-06-01", "anthropic-beta": "context-1m-2025-08-07,extended-cache-ttl-2025-04-11"}, json=_REQUEST
    )

    sent = gateway.upstream_requests[0]
    assert str(sent.url) == "https://anthropic.test/v1/messages"
    # Cache control, thinking and server tools are the upstream's to interpret; only the model name changes.
    assert gateway.upstream_json() == {**_REQUEST, "model": "claude-upstream"}
    assert (sent.headers["x-api-key"], sent.headers["anthropic-version"], sent.headers["anthropic-beta"]) == ("upstream-key", "2023-06-01", "context-1m-2025-08-07,extended-cache-ttl-2025-04-11")
    assert "authorization" not in sent.headers
    assert (response.status_code, response.json()) == (200, _ANSWER)
    entry = gateway.only_record()
    assert (entry.endpoint, entry.model, entry.upstream_model_name, entry.end_user, entry.status_code) == ("messages", "claude-default", "claude-upstream", "u-7", 200)
    usage = entry.usage
    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens, usage.cache_read_tokens, usage.cache_write_tokens, usage.source) == (510, 20, 530, 300, 200, "reported")


def test_a_caller_without_a_version_header_gets_the_default_one():
    gateway = Gateway(lambda request: httpx.Response(200, json=_ANSWER))
    _native(gateway)

    gateway.call("POST", MESSAGES, headers=AUTH, json=_REQUEST)

    sent = gateway.upstream_requests[0]
    assert sent.headers["anthropic-version"] == "2023-06-01" and "anthropic-beta" not in sent.headers


def test_a_native_stream_passes_through_byte_for_byte_and_its_usage_is_read():
    gateway = Gateway(lambda request: httpx.Response(200, headers=_SSE, stream=Chunks(_STREAM)))
    _native(gateway)

    response = gateway.call("POST", MESSAGES, headers=AUTH, json={**_REQUEST, "stream": True})

    assert response.content == b"".join(_STREAM)
    # Nothing of the OpenAI protocol is added to the request.
    assert "stream_options" not in gateway.upstream_json()
    entry = gateway.only_record()
    assert (entry.stream, entry.status_code, entry.error_type) == (True, 200, None)
    assert (entry.usage.prompt_tokens, entry.usage.completion_tokens, entry.usage.cache_read_tokens, entry.usage.cache_write_tokens) == (510, 20, 300, 200)
    assert entry.first_token_ms is not None


def test_an_anthropic_upstreams_rejection_is_relayed_in_its_own_envelope():
    refusal = {"type": "error", "error": {"type": "invalid_request_error", "message": "max_tokens: field required"}, "request_id": "req_1"}
    rejecting = Gateway(lambda request: httpx.Response(400, json=refusal))
    _native(rejecting)
    unauthorised = Gateway(lambda request: httpx.Response(401, json={"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}))
    _native(unauthorised)

    rejected = rejecting.call("POST", MESSAGES, headers=AUTH, json=_REQUEST)
    refused = unauthorised.call("POST", MESSAGES, headers=AUTH, json=_REQUEST)

    assert (rejected.status_code, rejected.json()) == (400, refusal)
    assert (rejecting.only_record().error_type, rejecting.only_record().error_code) == ("upstream_rejected", "invalid_request_error")
    # The upstream's credential failing is the gateway's problem, not the caller's key.
    assert (refused.status_code, refused.json()["type"], refused.json()["error"]["type"]) == (502, "error", "api_error")


def test_an_anthropic_model_is_not_served_as_a_chat_completion():
    gateway = Gateway(_completion)
    _native(gateway)

    response = gateway.call("POST", "/v1/chat/completions", headers=AUTH, json={"model": "claude-default", "messages": [{"role": "user", "content": "hi"}]})

    assert (response.status_code, response.json()["error"]["code"]) == (400, "model_endpoint_mismatch")
    assert "/v1/messages" in response.json()["error"]["message"]
    assert gateway.upstream_requests == []
    assert gateway.only_record().error_code == "model_endpoint_mismatch"


def test_deployments_of_both_protocols_under_one_name_each_get_their_own_request():
    """An alias may group an Anthropic deployment with an OpenAI-protocol one; a failed first call moves to the other."""
    openai_id = "f" * 32

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "anthropic.test":
            return httpx.Response(503, json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}})
        return _completion(request)

    gateway = Gateway(handler)
    _native(gateway)
    native = gateway.store.models["claude-default"]
    fallback = ResolvedModel(openai_id, "claude-default", "chat", UpstreamTarget(openai_id, "VLLM", "qwen-upstream", "http://upstream.test/v1", "upstream-key"), order=2)
    gateway.store.models["claude-default"] = [ResolvedModel(native.model_id, native.name, "chat", native.upstream, order=1), fallback]

    response = gateway.call("POST", MESSAGES, headers=AUTH, json=_REQUEST)

    first, second = gateway.upstream_requests
    assert (str(first.url), str(second.url)) == ("https://anthropic.test/v1/messages", "http://upstream.test/v1/chat/completions")
    assert json.loads(first.content)["system"] == [_CACHED]
    # The second deployment is sent the translated request and its answer is turned back into a message.
    translated = json.loads(second.content)
    assert translated["model"] == "qwen-upstream" and "thinking" not in translated and translated["messages"][0]["role"] == "system"
    assert second.headers["authorization"] == "Bearer upstream-key" and "x-api-key" not in second.headers
    assert (response.status_code, response.json()["type"], response.json()["content"]) == (200, "message", [{"type": "text", "text": "hi"}])
    assert [attempt.status_code for attempt in gateway.only_record().attempts] == [503, 200]


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        ({"input_tokens": 10, "output_tokens": 20}, (10, 20, 30, None, None)),
        ({"input_tokens": 10, "cache_read_input_tokens": 300, "cache_creation_input_tokens": 200, "output_tokens": 20}, (510, 20, 530, 300, 200)),
        ({"input_tokens": 10, "cache_creation_input_tokens": 0, "output_tokens": 0}, (10, 0, 10, None, 0)),
        ({"output_tokens": 5}, (0, 5, 5, None, None)),
    ],
)
def test_anthropic_usage_counts_cached_input_inside_the_prompt(usage, expected):
    read = anthropic_usage(usage)

    assert (read.prompt_tokens, read.completion_tokens, read.total_tokens, read.cache_read_tokens, read.cache_write_tokens) == expected


@pytest.mark.parametrize("usage", [None, {}, {"input_tokens": "10"}, {"cache_read_input_tokens": 5}, []])
def test_unreadable_anthropic_usage_is_unknown(usage):
    assert anthropic_usage(usage).source == "unavailable"


@pytest.mark.parametrize("size", [1, 7, 64, 4096])
def test_the_anthropic_tap_forwards_every_byte_whatever_the_chunking(size):
    stream = b"".join(_STREAM)
    tap = AnthropicUsageTap()

    forwarded = b"".join(tap.feed(stream[index : index + size]) for index in range(0, len(stream), size)) + tap.flush()

    assert forwarded == stream and tap.finished
    assert (tap.usage.prompt_tokens, tap.usage.completion_tokens, tap.usage.cache_write_tokens) == (510, 20, 200)


def test_a_stream_cut_before_its_last_events_keeps_the_usage_seen_so_far():
    tap = AnthropicUsageTap()

    tap.feed(b"".join(_STREAM[:4]))

    assert not tap.finished
    assert (tap.usage.prompt_tokens, tap.usage.completion_tokens) == (510, 1)


def test_cache_writes_are_charged_at_their_own_rate():
    price = price_from_entry({"input_cost_per_token": 3e-06, "output_cost_per_token": 15e-06, "cache_read_input_token_cost": 3e-07, "cache_creation_input_token_cost": 3.75e-06})
    assert price is not None and price.base.cache_write == D("0.00000375")

    # 10 fresh, 300 read from the cache, 200 written to it, 20 out.
    assert price.cost(510, 20, 300, 200) == 10 * D("0.000003") + 300 * D("0.0000003") + 200 * D("0.00000375") + 20 * D("0.000015")
    # Without a write rate, written tokens are ordinary input; counts beyond the prompt are not charged twice.
    plain = ModelPrice(base=Rates(input=D(1), output=D(0)))
    assert plain.cost(100, 0, 30, 20) == D(100)
    assert price.cost(100, 0, 80, 50) == 80 * D("0.0000003") + 20 * D("0.00000375")


async def test_an_anthropic_model_is_probed_with_a_messages_request():
    target = HealthTarget("tenant-1", "a", "chat", UpstreamTarget("a", "Anthropic", "claude-upstream", "https://anthropic.test", "upstream-key", dialect=ANTHROPIC))
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": "x"}})

    store, seen = await _round(handler, [target])

    (probe,) = seen
    assert (str(probe.url), probe.headers["x-api-key"], probe.headers["anthropic-version"]) == ("https://anthropic.test/v1/messages", "upstream-key", "2023-06-01")
    assert json.loads(probe.content) == {"model": "claude-upstream", "messages": [{"role": "user", "content": "test"}], "max_tokens": 1}
    # A rejected probe is not retried in OpenAI's reasoning-model shape, which Anthropic does not know.
    assert len(calls) == 1 and store.recorded[0].status == HEALTHY


def test_searches_anthropic_ran_itself_are_counted_in_the_usage_details():
    whole = anthropic_usage({"input_tokens": 10, "output_tokens": 5, "server_tool_use": {"web_search_requests": 2}})
    tap = AnthropicUsageTap()
    tap.feed(b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":10,"output_tokens":0}}}\n\n')
    tap.feed(b'event: message_delta\ndata: {"type":"message_delta","delta":{},"usage":{"output_tokens":5,"server_tool_use":{"web_search_requests":1}}}\n\n')

    assert (whole.total_tokens, whole.details) == (15, {"web_search_requests": 2, "web_search_by": "service"})
    assert (tap.usage.total_tokens, tap.usage.details) == (15, {"web_search_requests": 1, "web_search_by": "service"})
    # A call without searches has nothing to tell.
    assert anthropic_usage({"input_tokens": 10, "output_tokens": 5, "server_tool_use": {"web_search_requests": 0}}).details is None
