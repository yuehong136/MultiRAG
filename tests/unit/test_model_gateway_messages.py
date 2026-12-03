"""``/v1/messages``: what real Anthropic clients send and what they must get back."""

import asyncio
import base64
import json
import socket
import struct
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from api.model_gateway import anthropic, anthropic_stream
from api.model_gateway.catalog import UpstreamTarget
from api.model_gateway.store import ResolvedModel
from tests.unit.test_model_gateway_relay import _SSE, AUTH, Chunks, Gateway, _completion

MESSAGES = "/v1/messages"
ANTHROPIC = {"x-api-key": "caller-key", "anthropic-version": "2023-06-01"}
_HELLO: dict[str, Any] = {"model": "chat-default", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}
_WEATHER = {"name": "get_weather", "description": "weather", "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}}}
_USAGE = {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 7, "total_tokens": 107, "prompt_tokens_details": {"cached_tokens": 40}}}


def _chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
    return {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "up", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def _tool(index: int, arguments: str, name: str | None = None) -> dict[str, Any]:
    call: dict[str, Any] = {"index": index, "function": {"arguments": arguments}}
    if name is not None:
        call.update(id=f"call_{index}", type="function")
        call["function"]["name"] = name
    return call


async def _sse(chunks: list[dict[str, Any]], delay: float = 0.0) -> AsyncIterator[bytes]:
    for chunk in chunks:
        if delay:
            await asyncio.sleep(delay)
        yield b"data: " + json.dumps(chunk).encode() + b"\n\n"
    yield b"data: [DONE]\n\n"


async def _translate(chunks: list[dict[str, Any]], payload: dict[str, Any] | None = None, delay: float = 0.0) -> list[dict[str, Any]]:
    translation = await anthropic.translate_request({**_HELLO, "stream": True, **(payload or {})})
    events = []
    async for raw in translation.stream(_sse(chunks, delay)):
        lines = raw.decode().splitlines()
        assert lines[0] == f"event: {json.loads(lines[1][5:])['type']}"
        events.append(json.loads(lines[1][5:]))
    return events


def _blocks(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The content a client assembles from the events, with block order and nesting checked."""
    blocks: dict[int, dict[str, Any]] = {}
    open_index: int | None = None
    for event in events:
        if event["type"] == "content_block_start":
            assert open_index is None and event["index"] == len(blocks)
            open_index = event["index"]
            blocks[open_index] = {**event["content_block"], "_json": ""}
        elif event["type"] == "content_block_delta":
            assert event["index"] == open_index
            block, delta = blocks[event["index"]], event["delta"]
            assert {"text_delta": "text", "thinking_delta": "thinking", "input_json_delta": "tool_use"}[delta["type"]] == block["type"]
            if delta["type"] == "input_json_delta":
                block["_json"] += delta["partial_json"]
            else:
                key = "text" if delta["type"] == "text_delta" else "thinking"
                block[key] += delta[key]
        elif event["type"] == "content_block_stop":
            assert event["index"] == open_index
            open_index = None
    assert open_index is None
    result = []
    for block in blocks.values():
        raw = block.pop("_json")
        if block["type"] == "tool_use":
            block["input"] = json.loads(raw) if raw else {}
        result.append(block)
    return result


async def test_tool_arguments_that_arrive_with_the_tool_name_are_kept():
    # DashScope and vLLM put the first arguments in the chunk that names the tool.
    events = await _translate(
        [_chunk({"role": "assistant", "content": ""}), _chunk({"tool_calls": [_tool(0, '{"city":', "get_weather")]}), _chunk({"tool_calls": [_tool(0, '"Paris"}')]}), _chunk({}, "tool_calls"), _USAGE],
        {"tools": [_WEATHER]},
    )

    assert [(block["type"], block["name"], block["input"]) for block in _blocks(events)] == [("tool_use", "get_weather", {"city": "Paris"})]
    assert events[0]["type"] == "message_start" and events[0]["message"]["model"] == "chat-default" and events[0]["message"]["id"].startswith("msg_")
    assert [event["type"] for event in events[-2:]] == ["message_delta", "message_stop"]
    assert events[-2]["delta"] == {"stop_reason": "tool_use", "stop_sequence": None}


async def test_parallel_tool_calls_each_get_their_own_block_with_their_arguments():
    one_chunk_each = [_chunk({"tool_calls": [_tool(0, '{"x":1}', "a")]}), _chunk({"tool_calls": [_tool(1, '{"y":2}', "b")]}), _chunk({}, "tool_calls")]
    same_chunk = [_chunk({"content": "calling"}), _chunk({"tool_calls": [_tool(0, '{"x":1}', "a"), _tool(1, '{"y":2}', "b")]}), _chunk({}, "tool_calls")]

    assert [(block["name"], block["input"]) for block in _blocks(await _translate(one_chunk_each))] == [("a", {"x": 1}), ("b", {"y": 2})]
    blocks = _blocks(await _translate(same_chunk))
    assert [block["type"] for block in blocks] == ["text", "tool_use", "tool_use"]
    assert [(block["name"], block["input"]) for block in blocks[1:]] == [("a", {"x": 1}), ("b", {"y": 2})]


async def test_reasoning_becomes_a_thinking_block_before_the_text():
    events = await _translate(
        [_chunk({"role": "assistant", "reasoning_content": "AAA"}), _chunk({"reasoning_content": "BBB"}), _chunk({"content": "Hello"}), _chunk({"content": " world"}), _chunk({}, "stop"), _USAGE]
    )

    assert [(block["type"], block.get("thinking") or block.get("text")) for block in _blocks(events)] == [("thinking", "AAABBB"), ("text", "Hello world")]
    assert events[-2]["delta"]["stop_reason"] == "end_turn"
    # Cached input is reported apart from input_tokens, as Anthropic counts it.
    assert events[-2]["usage"] == {"input_tokens": 60, "output_tokens": 7, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 40}


async def test_concurrent_streams_do_not_see_each_others_events():
    first = [_chunk({"tool_calls": [_tool(0, '{"a":1}', "tool_of_a")]}), _chunk({}, "tool_calls")]
    second = [_chunk({"content": "B1"}), _chunk({"content": "B2"}), _chunk({}, "stop")]

    a, b = await asyncio.gather(_translate(first, delay=0.01), _translate(second, delay=0.01))

    assert [(block["type"], block.get("name")) for block in _blocks(a)] == [("tool_use", "tool_of_a")]
    assert [(block["type"], block.get("text")) for block in _blocks(b)] == [("text", "B1B2")]


async def test_a_silent_upstream_is_bridged_with_pings(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(anthropic_stream, "PING_INTERVAL_SECONDS", 0.02)

    events = await _translate([_chunk({"content": "late"}), _chunk({}, "stop")], delay=0.07)

    kinds = [event["type"] for event in events]
    # The message opens before the first ping, so a client never sees a ping outside a message.
    assert kinds[:2] == ["message_start", "ping"] and kinds.count("message_start") == 1
    assert [block["text"] for block in _blocks([event for event in events if event["type"] != "ping"])] == ["late"]


@pytest.mark.parametrize(("finish", "expected"), [("length", "max_tokens"), ("content_filter", "refusal"), ("stop", "end_turn"), ("function_call", "tool_use")])
async def test_finish_reasons_map_to_anthropics_stop_reasons(finish: str, expected: str):
    events = await _translate([_chunk({"content": "x"}), _chunk({}, finish)])

    assert events[-2]["delta"]["stop_reason"] == expected


async def test_what_an_openai_upstream_cannot_take_is_translated_or_left_out():
    payload = {
        **_HELLO,
        "top_k": 5,
        "stop_sequences": ["END"],
        "metadata": {"user_id": "u1"},
        "thinking": {"type": "enabled", "budget_tokens": 4000},
        "output_config": {"effort": "high"},
        "context_management": {"edits": []},
        "service_tier": "auto",
        "system": "be brief",
        "tools": [_WEATHER, {"type": "bash_20250124", "name": "bash"}, {"type": "web_search_20250305", "name": "web_search", "max_uses": 3}],
        "messages": [
            {"role": "system", "content": "mid system"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "hi"},
                    {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "doc text"}},
                    {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="}},
                ],
            },
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "hmm", "signature": "sig"},
                    {"type": "text", "text": "calling"},
                    {"type": "tool_use", "id": "t1", "name": "get_weather", "input": {"city": "Paris"}},
                ],
            },
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "sunny"}]}]},
        ],
    }

    body = (await anthropic.translate_request(payload)).body

    assert not body.keys() & {"top_k", "stop_sequences", "thinking", "output_config", "context_management", "service_tier", "web_search_options", "metadata"}
    assert (body["stop"], body["user"]) == (["END"], "u1")
    # Server-side tools run at Anthropic only; the function tool is all that is left.
    assert [(tool["type"], tool["function"]["name"]) for tool in body["tools"]] == [("function", "get_weather")]
    system, user, assistant, tool = body["messages"]
    assert system["role"] == "system" and "be brief" in json.dumps(system) and "mid system" in json.dumps(system)
    assert [part["type"] for part in user["content"]] == ["text", "text", "file"] and user["content"][1]["text"] == "doc text"
    assert user["content"][2]["file"]["file_data"].startswith("data:application/pdf;base64,")
    assert "thinking_blocks" not in assistant and assistant["tool_calls"][0]["function"]["name"] == "get_weather"
    assert (tool["role"], tool["tool_call_id"], tool["content"]) == ("tool", "t1", "sunny")


async def test_image_blocks_become_image_parts_of_the_chat_request():
    payload = {
        **_HELLO,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}},
                    {"type": "image", "source": {"type": "url", "url": "https://images.test/cat.png"}},
                    {"type": "text", "text": "compare these"},
                ],
            }
        ],
    }

    content = (await anthropic.translate_request(payload)).body["messages"][-1]["content"]

    assert [part["type"] for part in content] == ["image_url", "image_url", "text"]
    assert content[0]["image_url"]["url"] == "data:image/png;base64,iVBORw0KGgo="
    assert content[1]["image_url"]["url"] == "https://images.test/cat.png"


async def test_stop_sequences_reach_the_upstream_as_at_most_four_strings():
    capped = (await anthropic.translate_request({**_HELLO, "stop_sequences": ["a", "b", 3, "c", "d", "e"]})).body
    malformed = (await anthropic.translate_request({**_HELLO, "stop_sequences": "END"})).body

    assert capped["stop"] == ["a", "b", "c", "d"] and "stop_sequences" not in capped
    assert not malformed.keys() & {"stop", "stop_sequences"}


async def test_a_tool_is_sent_as_a_function_without_anthropics_own_fields():
    tool = {**_WEATHER, "type": "custom", "strict": True, "eager_input_streaming": True}

    body = (await anthropic.translate_request({**_HELLO, "tools": [tool], "tool_choice": {"type": "none"}})).body

    function = {"name": "get_weather", "description": "weather", "parameters": _WEATHER["input_schema"], "strict": True}
    assert (body["tools"], body["tool_choice"]) == ([{"type": "function", "function": function}], "none")


async def test_translating_prints_nothing_for_a_model_name_litellm_does_not_know(capsys: pytest.CaptureFixture[str]):
    await anthropic.translate_request({**_HELLO, "model": "the-operators-own-name", "thinking": {"type": "enabled", "budget_tokens": 2048}})

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")


def test_a_complete_answer_uses_anthropics_ids_names_and_block_shapes():
    def answer(request: httpx.Request) -> httpx.Response:
        call = {"id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": '{"city":"Paris"}'}}
        message = {"role": "assistant", "content": "", "reasoning_content": "think", "tool_calls": [call]}
        usage = {"prompt_tokens": 100, "completion_tokens": 7, "total_tokens": 107, "prompt_tokens_details": {"cached_tokens": 40}}
        return httpx.Response(200, json={"id": "chatcmpl-1", "model": "qwen-upstream", "choices": [{"index": 0, "finish_reason": "tool_calls", "message": message}], "usage": usage})

    gateway = Gateway(answer)

    response = gateway.call("POST", MESSAGES, headers=ANTHROPIC, json={**_HELLO, "tools": [_WEATHER], "metadata": {"user_id": "u1"}})

    message = response.json()
    assert message["id"].startswith("msg_") and message["model"] == "chat-default" and message["stop_reason"] == "tool_use"
    assert message["content"] == [{"type": "thinking", "thinking": "think", "signature": ""}, {"type": "tool_use", "id": "c1", "name": "get_weather", "input": {"city": "Paris"}}]
    assert message["usage"] == {"input_tokens": 60, "output_tokens": 7, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 40}
    assert response.headers["request-id"] == response.headers["x-request-id"]
    # Anthropic names the end user in metadata; the call log keeps it.
    assert gateway.only_record().end_user == "u1"


@pytest.mark.parametrize(
    ("user_id", "expected"),
    [
        # Claude Code behind a gateway has no account: its installation is the user, whatever the session.
        (json.dumps({"device_id": "ab" * 32, "account_uuid": "", "session_id": "fa2dc8e7-cc0a-4795-9faa-103cc878f3c4"}), "ab" * 32),
        (json.dumps({"device_id": "ab" * 32, "account_uuid": "0c6f2f0e-acct", "session_id": "fa2dc8e7"}), "0c6f2f0e-acct"),
        # Anything else is the caller's own name for the user and is kept as it is.
        ('{"team": "search"}', '{"team": "search"}'),
        ("{not json", "{not json"),
        ("u1", "u1"),
    ],
)
def test_the_end_user_of_a_claude_code_call_is_its_account_or_installation_not_its_session(user_id: str, expected: str):
    gateway = Gateway(_completion)

    gateway.call("POST", MESSAGES, headers=ANTHROPIC, json={**_HELLO, "metadata": {"user_id": user_id}})

    assert gateway.only_record().end_user == expected


def test_a_refusal_in_the_upstream_message_is_reported_as_a_refusal():
    def answer(request: httpx.Request) -> httpx.Response:
        message = {"role": "assistant", "content": None, "refusal": "I cannot help with that."}
        usage = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
        return httpx.Response(200, json={"id": "chatcmpl-1", "model": "qwen-upstream", "choices": [{"index": 0, "finish_reason": "stop", "message": message}], "usage": usage})

    refused = Gateway(answer).call("POST", MESSAGES, headers=ANTHROPIC, json=_HELLO).json()
    answered = Gateway(_completion).call("POST", MESSAGES, headers=ANTHROPIC, json=_HELLO).json()

    assert (refused["stop_reason"], refused["stop_details"]["type"], refused["content"]) == ("refusal", "refusal", [{"type": "text", "text": "I cannot help with that."}])
    assert (answered["stop_reason"], answered["stop_details"]) == ("end_turn", None)


def test_a_streamed_call_through_the_gateway_carries_tools_and_usage():
    chunks = [_chunk({"tool_calls": [_tool(0, '{"city":"Paris"}', "get_weather")]}), _chunk({}, "tool_calls"), _USAGE]
    stream = Chunks([b"data: " + json.dumps(chunk).encode() + b"\n\n" for chunk in chunks] + [b"data: [DONE]\n\n"])
    gateway = Gateway(lambda request: httpx.Response(200, headers=_SSE, stream=stream))

    response = gateway.call("POST", MESSAGES, headers=ANTHROPIC, json={**_HELLO, "stream": True, "tools": [_WEATHER]})

    events = [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]
    assert [(block["name"], block["input"]) for block in _blocks(events)] == [("get_weather", {"city": "Paris"})]
    assert events[-2]["usage"]["input_tokens"] == 60 and events[-2]["usage"]["cache_read_input_tokens"] == 40
    assert gateway.only_record().usage.total_tokens == 107


def test_count_tokens_answers_locally_and_checks_access():
    gateway = Gateway(_completion)

    counted = gateway.call("POST", f"{MESSAGES}/count_tokens", headers=ANTHROPIC, json={"model": "chat-default", "messages": [{"role": "user", "content": "hello there"}], "tools": [_WEATHER]})
    longer = gateway.call("POST", f"{MESSAGES}/count_tokens", headers=ANTHROPIC, json={"model": "chat-default", "messages": [{"role": "user", "content": "hello there " * 50}]})
    hidden = gateway.call("POST", f"{MESSAGES}/count_tokens", headers=ANTHROPIC, json={"model": "restricted", "messages": [{"role": "user", "content": "x"}]})
    anonymous = gateway.call("POST", f"{MESSAGES}/count_tokens", json={"model": "chat-default", "messages": [{"role": "user", "content": "x"}]})

    assert counted.status_code == 200 and set(counted.json()) == {"input_tokens"} and counted.json()["input_tokens"] > 0
    assert longer.json()["input_tokens"] > counted.json()["input_tokens"]
    assert (hidden.status_code, hidden.json()["error"]["type"]) == (403, "permission_error")
    assert (anonymous.status_code, anonymous.json()["type"]) == (401, "error")
    # Nothing is sent upstream and nothing is logged as a call.
    assert gateway.upstream_requests == [] and gateway.store.records == []


async def test_counting_looks_nothing_up_on_the_network_whatever_the_model_is_called(monkeypatch: pytest.MonkeyPatch):
    lookups: list[object] = []

    def lookup(host: object, *args: object, **kwargs: object) -> None:
        lookups.append(host)
        raise OSError("this test has no network")

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    image = {"type": "image", "source": {"type": "url", "url": "https://images.test/cat.png"}}
    payload = {"messages": [{"role": "user", "content": [image, {"type": "text", "text": "what is this"}]}], "tools": [_WEATHER]}

    # By these names LiteLLM would choose tokenizers it has to download (Llama, Cohere, OpenAI's older encodings);
    # it would also fetch the image to measure it.
    counts = [await anthropic.count_tokens({**payload, "model": model}) for model in ("chat-default", "llama-3-70b", "command-r-plus", "davinci", "gpt-4o")]

    # An inline image is measured from its own bytes (here the header of a 2048 x 2048 PNG), still without a lookup.
    header = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 2048, 2048) + b"\x08\x02\x00\x00\x00"
    inline = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(header).decode()}}
    measured = await anthropic.count_tokens({"model": "chat-default", "messages": [{"role": "user", "content": [inline, {"type": "text", "text": "what is this"}]}], "tools": [_WEATHER]})

    assert lookups == []
    assert counts[0] > 0 and len(set(counts)) == 1
    assert measured > counts[0]


def test_models_are_listed_in_the_shape_the_caller_speaks():
    gateway = Gateway(_completion)

    page = gateway.call("GET", "/v1/models", headers=ANTHROPIC).json()
    listing = gateway.call("GET", "/v1/models", headers=AUTH).json()

    assert listing["object"] == "list" and {model["object"] for model in listing["data"]} == {"model"}
    assert [model["id"] for model in page["data"]] == [model["id"] for model in listing["data"]]
    assert all(model["type"] == "model" and model["display_name"] == model["id"] and model["created_at"].endswith("Z") for model in page["data"])
    assert (page["has_more"], page["first_id"], page["last_id"]) == (False, page["data"][0]["id"], page["data"][-1]["id"])


def test_unknown_paths_under_messages_fail_in_anthropics_envelope():
    gateway = Gateway(_completion)

    missing = gateway.call("POST", f"{MESSAGES}/batches", headers=ANTHROPIC, json={})
    wrong_method = gateway.call("GET", MESSAGES, headers=ANTHROPIC)

    assert (missing.status_code, missing.json()["type"], missing.json()["error"]["type"]) == (404, "error", "not_found_error")
    assert wrong_method.status_code == 405 and wrong_method.json()["type"] == "error"
    assert missing.json()["request_id"] == missing.headers["request-id"]


def test_a_timeout_is_reported_as_anthropics_timeout_error():
    assert anthropic.error_type(504) == "timeout_error"
    assert anthropic.error_body(429, "slow down", "req-1") == {"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}, "request_id": "req-1"}


def _refusing_max_tokens(request: httpx.Request) -> httpx.Response:
    """OpenAI's newer models: the old name of the output limit is an error."""
    if "max_tokens" in json.loads(request.content):
        message = "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead."
        return httpx.Response(400, json={"error": {"message": message, "type": "invalid_request_error", "param": "max_tokens", "code": "unsupported_parameter"}})
    return _completion(request)


def test_an_openai_upstream_is_sent_the_output_limit_under_its_current_name():
    gateway = Gateway(_refusing_max_tokens)
    model = gateway.store.models["chat-default"]
    gateway.store.models["chat-default"] = ResolvedModel(model.model_id, model.name, "chat", UpstreamTarget(model.model_id, "OpenAI", "gpt-upstream", "https://api.openai.test/v1", "upstream-key"))

    response = gateway.call("POST", "/v1/messages", headers=AUTH, json=_HELLO)

    (sent,) = gateway.upstream_requests
    body = json.loads(sent.content)
    assert (response.status_code, body["max_completion_tokens"], "max_tokens" in body) == (200, 64, False)


def test_another_upstream_that_refuses_max_tokens_is_asked_again_and_remembered():
    """A GPT model behind a relay is registered as some other provider; its answer says which name it takes."""
    gateway = Gateway(_refusing_max_tokens)

    first = gateway.call("POST", "/v1/messages", headers=AUTH, json=_HELLO)

    assert (first.status_code, first.json()["content"]) == (200, [{"type": "text", "text": "hi"}])
    assert [("max_tokens" in json.loads(request.content), "max_completion_tokens" in json.loads(request.content)) for request in gateway.upstream_requests] == [(True, False), (False, True)]
    assert (gateway.only_record().status_code, gateway.only_record().usage.total_tokens) == (200, 5)

    # Within the same data plane the deployment is not asked the wrong way twice.
    with TestClient(gateway.app) as client:
        for _ in range(2):
            assert client.post("/v1/messages", headers=AUTH, json=_HELLO).status_code == 200
            assert client.post("/v1/messages", headers=AUTH, json=_HELLO).status_code == 200
    assert sum("max_tokens" in json.loads(request.content) for request in gateway.upstream_requests[2:]) == 1


def test_other_rejections_and_the_callers_own_chat_completions_are_not_reworded():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": "Unsupported value: 'temperature' does not support 0.2 with this model.", "type": "invalid_request_error", "param": "temperature", "code": "unsupported_value"}},
        )

    rejecting = Gateway(handler)
    refused = rejecting.call("POST", "/v1/messages", headers=AUTH, json={**_HELLO, "temperature": 0.2})
    passing = Gateway(_refusing_max_tokens)
    direct = passing.call("POST", "/v1/chat/completions", headers=AUTH, json={"model": "chat-default", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]})

    # The upstream's verdict on the caller's own parameter is relayed, in Anthropic's envelope.
    assert (refused.status_code, refused.json()["type"], "temperature" in refused.json()["error"]["message"], len(rejecting.upstream_requests)) == (400, "error", True, 1)
    # A chat completion is the caller's request as written; the gateway does not rewrite it.
    assert (direct.status_code, direct.json()["error"]["code"], len(passing.upstream_requests)) == (400, "unsupported_parameter", 1)


_TOOL = {"name": "get_weather", "description": "weather", "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}}}
_AGENT = {**_HELLO, "tools": [_TOOL], "thinking": {"type": "enabled", "budget_tokens": 4000}}


def _refusing_reasoning_with_tools(request: httpx.Request) -> httpx.Response:
    """An OpenAI model that reasons with function tools on the Responses API only."""
    body = json.loads(request.content)
    if "max_tokens" in body:
        return _refusing_max_tokens(request)
    if body.get("tools") and body.get("reasoning_effort", "medium") != "none":
        message = "Function tools with reasoning_effort are not supported for gpt-upstream in /v1/chat/completions. To use function tools, use /v1/responses or set reasoning_effort to 'none'."
        return httpx.Response(400, json={"error": {"message": message, "type": "invalid_request_error", "param": None, "code": None}})
    return _completion(request)


def test_a_model_that_refuses_reasoning_with_tools_keeps_the_tools():
    gateway = Gateway(_refusing_reasoning_with_tools)

    with TestClient(gateway.app) as client:
        first = client.post("/v1/messages", headers=AUTH, json=_AGENT)
        again = client.post("/v1/messages", headers=AUTH, json=_AGENT)
        plain = client.post("/v1/messages", headers=AUTH, json={**_HELLO, "thinking": _AGENT["thinking"]})

    assert (first.status_code, again.status_code, plain.status_code) == (200, 200, 200)
    sent = [json.loads(request.content) for request in gateway.upstream_requests]
    # One deployment may need both rewordings; each is learned from its own refusal, then remembered.
    assert [("max_tokens" in body, body.get("reasoning_effort")) for body in sent[:3]] == [(True, sent[0]["reasoning_effort"]), (False, sent[0]["reasoning_effort"]), (False, "none")]
    assert sent[0]["reasoning_effort"] != "none" and [tool["function"]["name"] for tool in sent[2]["tools"]] == ["get_weather"]
    assert (len(sent), sent[3]["reasoning_effort"], "max_completion_tokens" in sent[3]) == (5, "none", True)
    # Without tools nothing stands in the way of reasoning, so the caller's thinking is passed on.
    assert "tools" not in sent[4] and sent[4]["reasoning_effort"] == sent[0]["reasoning_effort"]
    assert [entry.status_code for entry in gateway.store.records] == [200, 200, 200]


def test_a_refusal_that_a_rewording_did_not_cure_is_relayed():
    def handler(request: httpx.Request) -> httpx.Response:
        message = "Function tools with reasoning_effort are not supported for gpt-upstream in /v1/chat/completions. To use function tools, use /v1/responses or set reasoning_effort to 'none'."
        return httpx.Response(400, json={"error": {"message": message, "type": "invalid_request_error"}})

    gateway = Gateway(handler)

    response = gateway.call("POST", "/v1/messages", headers=AUTH, json=_AGENT)

    # Asked once more with the rewording and no further; the upstream's own words reach the caller.
    assert (response.status_code, len(gateway.upstream_requests), "/v1/responses" in response.json()["error"]["message"]) == (400, 2, True)
