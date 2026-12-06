"""``/v1/responses`` for models whose service has no Responses API: the request as a chat completion, and the way back."""

import asyncio
import importlib
import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from api.model_gateway import open_responses, responses_bridge
from api.model_gateway.catalog import ANTHROPIC, UpstreamTarget, chat_endpoints, upstream_from_config
from api.model_gateway.responses_stream import CUT_SHORT, ResponseStream, ToolNames, response_object, usage_fields
from api.model_gateway.store import ResolvedModel
from tests.unit.test_model_gateway_relay import _SSE, AUTH, Chunks, Gateway

RESPONSES = "/v1/responses"
NATIVE_ID, BRIDGED_ID = "9" * 32, "7" * 32
_EXEC = {
    "type": "function",
    "name": "exec_command",
    "description": "Runs a command.",
    "strict": False,
    "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}, "required": ["cmd"]},
}
_AGENTS = {
    "type": "namespace",
    "name": "multi_agent_v1",
    "description": "Agents.",
    "tools": [{"type": "function", "name": "spawn_agent", "description": "Starts one.", "strict": False, "parameters": {"type": "object", "properties": {"message": {"type": "string"}}}}],
}
_PATCH = {"type": "custom", "name": "apply_patch", "description": "Patches files.", "format": {"type": "grammar", "syntax": "lark", "definition": "start: /.+/"}}
_SEARCH = {"type": "web_search", "external_web_access": False}
# What Codex 0.172.0 sends once a turn has thought, said something and called tools (see the client corpus).
_REQUEST: dict[str, Any] = {
    "model": "bridged",
    "instructions": "You are a coding agent.",
    "stream": True,
    "tools": [_EXEC, _AGENTS, _PATCH, _SEARCH],
    "tool_choice": "auto",
    "parallel_tool_calls": True,
    "reasoning": {"effort": "medium", "summary": "auto"},
    "store": False,
    "include": ["reasoning.encrypted_content"],
    "prompt_cache_key": "thread-1",
    "max_output_tokens": 4096,
    "input": [
        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Permissions."}]},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Environment."}, {"type": "input_text", "text": "Read a."}]},
        {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "I should read."}], "content": None, "encrypted_content": None},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Reading."}]},
        {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "exec_command", "arguments": '{"cmd": "cat a"}', "status": "completed"},
        {"type": "function_call", "id": "fc_2", "call_id": "call_2", "name": "spawn_agent", "namespace": "multi_agent_v1", "arguments": '{"message": "go"}'},
        {"type": "function_call_output", "call_id": "call_1", "output": "file a"},
        {"type": "function_call_output", "call_id": "call_2", "output": "spawned"},
        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "The sandbox changed."}]},
        {"type": "message", "role": "user", "content": "go on"},
    ],
}
_CHAT_USAGE = {"prompt_tokens": 1200, "completion_tokens": 30, "total_tokens": 1230, "prompt_tokens_details": {"cached_tokens": 1000}, "completion_tokens_details": {"reasoning_tokens": 7}}
_USAGE = {"input_tokens": 1200, "input_tokens_details": {"cached_tokens": 1000}, "output_tokens": 30, "output_tokens_details": {"reasoning_tokens": 7}, "total_tokens": 1230}


def _translated(request: dict[str, Any]) -> responses_bridge.Bridge:
    return asyncio.run(responses_bridge.translate_request(request))


def _chunk(delta: dict[str, Any], finish: str | None = None, **more: Any) -> dict[str, Any]:
    return {"id": "chatcmpl-1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **more}


def _call(index: int | None, arguments: str, name: str | None = None, call_id: str | None = None) -> dict[str, Any]:
    fragment: dict[str, Any] = {"function": {"arguments": arguments}}
    if index is not None:
        fragment["index"] = index
    if name is not None:
        fragment |= {"id": call_id, "type": "function"}
        fragment["function"]["name"] = name
    return {"tool_calls": [fragment]}


def _run(chunks: list[dict[str, Any]], request: dict[str, Any] | None = None, names: ToolNames | None = None, *, done: bool = True) -> list[dict[str, Any]]:
    state = ResponseStream(request or {"model": "bridged"}, names)
    events = [event for chunk in chunks for event in state.feed(chunk)]
    state.done = done
    return [*events, *state.finish()]


def _kinds(events: list[dict[str, Any]]) -> list[str]:
    return [event["type"] for event in events]


def _sse(chunks: list[dict[str, Any]], *, done: bool = True) -> list[bytes]:
    return [b"data: " + json.dumps(chunk).encode() + b"\n\n" for chunk in chunks] + ([b"data: [DONE]\n\n"] if done else [])


def _read(stream: bytes) -> list[dict[str, Any]]:
    events = []
    for block in stream.decode("utf-8").split("\n\n"):
        if block.strip():
            name, data = block.split("\n", 1)
            events.append(json.loads(data.removeprefix("data: ")))
            assert name == f"event: {events[-1]['type']}"
    return events


# -- the request ------------------------------------------------------------------------------------------------------


def test_a_codex_request_becomes_a_chat_completion_every_service_takes():
    body = _translated(_REQUEST).body

    assert [message["role"] for message in body["messages"]] == ["system", "user", "assistant", "tool", "tool", "system", "user"]
    # ``instructions`` and the developer turn the conversation opens with are one system message; text parts are strings.
    assert body["messages"][0] == {"role": "system", "content": "You are a coding agent.\n\nPermissions."}
    assert body["messages"][1] == {"role": "user", "content": "Environment.\n\nRead a."}
    # One turn of the model is one assistant message: what it thought, what it said and every tool it called.
    assert body["messages"][2] == {
        "role": "assistant",
        "content": "Reading.",
        "reasoning_content": "I should read.",
        "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "exec_command", "arguments": '{"cmd": "cat a"}'}},
            {"id": "call_2", "type": "function", "function": {"name": "multi_agent_v1__spawn_agent", "arguments": '{"message": "go"}'}},
        ],
    }
    assert body["messages"][3:5] == [{"role": "tool", "tool_call_id": "call_1", "content": "file a"}, {"role": "tool", "tool_call_id": "call_2", "content": "spawned"}]
    # A developer turn later in the conversation stays where it was said.
    assert body["messages"][5:] == [{"role": "system", "content": "The sandbox changed."}, {"role": "user", "content": "go on"}]
    assert (body["model"], body["stream"], body["stream_options"]) == ("bridged", True, {"include_usage": True})
    assert (body["max_tokens"], body["reasoning_effort"], body["tool_choice"], body["parallel_tool_calls"]) == (4096, "medium", "auto", True)
    # Nothing of the Responses API, and none of LiteLLM's own parameters, goes to the service.
    assert set(body) == {"model", "messages", "tools", "tool_choice", "parallel_tool_calls", "max_tokens", "reasoning_effort", "stream", "stream_options"}


def test_functions_namespaces_and_custom_tools_are_offered_and_hosted_tools_are_not():
    tools = _translated(_REQUEST).body["tools"]

    assert [tool["function"]["name"] for tool in tools] == ["exec_command", "multi_agent_v1__spawn_agent", "apply_patch"]
    assert {tool["type"] for tool in tools} == {"function"}
    assert tools[0]["function"] == {"name": "exec_command", "description": "Runs a command.", "parameters": _EXEC["parameters"]}
    # A custom tool takes free-form text; as a function it takes that text as one string.
    assert tools[2]["function"]["parameters"]["required"] == ["content"]
    assert "web_search" not in json.dumps(tools)


def test_a_request_without_usable_tools_carries_no_tool_fields():
    body = _translated({"model": "bridged", "input": "hi", "tools": [_SEARCH], "tool_choice": {"type": "web_search"}, "parallel_tool_calls": True}).body

    assert body == {"model": "bridged", "messages": [{"role": "user", "content": "hi"}]}


@pytest.mark.parametrize(
    ("choice", "expected"),
    [
        ("required", "required"),
        ("none", "none"),
        ({"type": "function", "name": "exec_command"}, {"type": "function", "function": {"name": "exec_command"}}),
        ({"type": "custom", "name": "apply_patch"}, {"type": "function", "function": {"name": "apply_patch"}}),
        ({"type": "allowed_tools", "mode": "required", "tools": [{"type": "function", "name": "exec_command"}]}, "required"),
        ({"type": "allowed_tools", "mode": "auto", "tools": []}, "auto"),
        # A hosted tool that is not offered cannot be forced.
        ({"type": "web_search"}, "auto"),
        ({"type": "function", "name": "not_declared"}, "auto"),
    ],
)
def test_tool_choice_is_told_in_chat_terms(choice, expected):
    assert _translated({**_REQUEST, "tool_choice": choice}).body["tool_choice"] == expected


def test_what_a_tool_returned_as_an_image_follows_the_tool_results_in_a_user_message():
    picture = {"type": "input_image", "image_url": "data:image/png;base64,iVBORw0KGgo="}
    request = {
        "model": "bridged",
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "look"}, picture]},
            {"type": "function_call", "call_id": "call_1", "name": "view_image", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call_1", "output": [{"type": "input_text", "text": "what it shows"}, picture]},
        ],
        "tools": [{"type": "function", "name": "view_image", "parameters": {"type": "object", "properties": {}}}],
    }

    messages = _translated(request).body["messages"]

    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo=", "detail": "auto"}}
    assert messages[0] == {"role": "user", "content": [{"type": "text", "text": "look"}, image]}
    # Chat completions takes pictures in user messages only; the tool message says where its picture went.
    assert messages[2] == {"role": "tool", "tool_call_id": "call_1", "content": "what it shows\n[Attached in the next message.]"}
    assert messages[3] == {"role": "user", "content": [{"type": "text", "text": "Returned by tool call call_1:"}, image]}


def test_records_of_hosted_tools_and_unreadable_reasoning_are_left_out():
    request = {
        "model": "bridged",
        "input": [
            {"role": "user", "content": "search it"},
            {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "gAAAA-only-its-service-reads-this"},
            {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": {"type": "search", "query": "x"}},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Found it."}]},
            {"role": "user", "content": "thanks"},
        ],
    }

    assert _translated(request).body["messages"] == [{"role": "user", "content": "search it"}, {"role": "assistant", "content": "Found it."}, {"role": "user", "content": "thanks"}]


def test_sampling_settings_and_a_structured_answer_are_carried_over():
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}
    request = {
        "model": "bridged",
        "input": "hi",
        "temperature": 0.2,
        "top_p": 0.9,
        "presence_penalty": 0.5,
        "frequency_penalty": 0.25,
        "user": "job-7",
        "metadata": {"run": "1"},
        "service_tier": "priority",
        "truncation": "auto",
        "text": {"format": {"type": "json_schema", "name": "answer", "schema": schema, "strict": True}},
    }

    body = _translated(request).body

    assert body == {
        "model": "bridged",
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0.2,
        "top_p": 0.9,
        "presence_penalty": 0.5,
        "frequency_penalty": 0.25,
        "user": "job-7",
        "response_format": {"type": "json_schema", "json_schema": {"name": "answer", "schema": schema, "strict": True}},
    }


@pytest.mark.parametrize(
    ("extra", "field"),
    [
        ({"previous_response_id": "resp_1"}, "previous_response_id"),
        ({"conversation": "conv_1"}, "conversation"),
        ({"prompt": {"id": "pmpt_1"}}, "prompt"),
        ({"background": True}, "background"),
        ({"input": [{"type": "item_reference", "id": "msg_1"}]}, "input[0]"),
        ({"input": [{"role": "user", "content": "hi"}, {"type": "compaction", "id": "cmp_1", "encrypted_content": "gAAAA"}]}, "input[1]"),
    ],
)
def test_a_request_that_refers_to_stored_state_is_not_answered_without_it(extra, field):
    request = {"model": "bridged", "input": "hi", **extra}

    assert responses_bridge.stored_state(request) == field
    with pytest.raises(ValueError, match="nothing is kept between requests"):
        _translated(request)


@pytest.mark.parametrize("source", [None, "", [], ["hi"], 7])
def test_a_request_without_input_is_refused(source):
    with pytest.raises(ValueError, match="input"):
        _translated({"model": "bridged", "input": source})


def test_litellms_process_wide_tool_call_cache_is_never_filled():
    """Its way back keeps tool calls by call id for every caller of the process; ids like ``call_1`` repeat across owners."""
    bridge = _translated(_REQUEST)
    completion = {
        "choices": [{"message": {"content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "exec_command", "arguments": "{}"}}]}, "finish_reason": "tool_calls"}]
    }

    bridge.response(json.dumps(completion).encode())

    cache = importlib.import_module(responses_bridge._TRANSFORM_MODULE).TOOL_CALLS_CACHE
    assert cache.get_cache(key="call_1") is None


# -- the answer, as events --------------------------------------------------------------------------------------------


def test_a_text_answer_is_told_in_the_specifications_order():
    events = _run([_chunk({"role": "assistant", "content": ""}), _chunk({"content": "po"}), _chunk({"content": "ng"}), _chunk({}, "stop"), {"choices": [], "usage": _CHAT_USAGE}])

    assert _kinds(events) == [
        "response.created",
        "response.in_progress",
        "response.output_item.added",
        "response.content_part.added",
        "response.output_text.delta",
        "response.output_text.delta",
        "response.output_text.done",
        "response.content_part.done",
        "response.output_item.done",
        "response.completed",
    ]
    assert [event["sequence_number"] for event in events] == list(range(len(events)))
    created, final = events[0]["response"], events[-1]["response"]
    assert (created["status"], created["output"], created["usage"], created["completed_at"]) == ("in_progress", [], None, None)
    assert final["id"] == created["id"] and final["id"].startswith("resp_") and final["status"] == "completed" and final["completed_at"] >= final["created_at"]
    (message,) = final["output"]
    assert message == {"id": message["id"], "type": "message", "status": "completed", "role": "assistant", "content": [{"type": "output_text", "text": "pong", "annotations": [], "logprobs": []}]}
    assert events[2] == {"type": "response.output_item.added", "sequence_number": 2, "output_index": 0, "item": {**message, "status": "in_progress", "content": []}}
    assert [event["delta"] for event in events if event["type"] == "response.output_text.delta"] == ["po", "ng"]
    assert {event["item_id"] for event in events[3:8]} == {message["id"]} and events[6]["text"] == "pong"
    # Cached input and reasoning output are where the Responses API reports them.
    assert final["usage"] == _USAGE


def test_every_response_object_has_what_the_open_responses_specification_requires():
    request = {"model": "bridged", "instructions": "be brief", "tools": [_EXEC], "temperature": 0.3, "reasoning": {"effort": "low"}, "max_output_tokens": 64, "store": True}

    events = _run([_chunk({"content": "pong"}, "stop")], request)

    for response in (event["response"] for event in events if "response" in event):
        # Nothing was missing for ``open_responses`` to add, in progress or complete.
        assert open_responses.complete(dict(response), {}) is False
        assert (response["object"], response["model"], response["instructions"], response["temperature"], response["max_output_tokens"]) == ("response", "bridged", "be brief", 0.3, 64)
        assert response["reasoning"] == {"effort": "low", "summary": None} and response["tools"][0]["name"] == "exec_command"
        # Nothing is kept here, whatever the caller asked for.
        assert response["store"] is False and response["previous_response_id"] is None


def test_thinking_comes_first_as_a_reasoning_item_with_its_text_as_the_summary():
    events = _run([_chunk({"reasoning_content": "I should "}), _chunk({"reasoning_content": "read."}), _chunk({"content": "Reading."}), _chunk({}, "stop")])

    assert _kinds(events)[2:11] == [
        "response.output_item.added",
        "response.reasoning_summary_part.added",
        "response.reasoning_summary_text.delta",
        "response.reasoning_summary_text.delta",
        "response.reasoning_summary_text.done",
        "response.reasoning_summary_part.done",
        "response.output_item.done",
        "response.output_item.added",
        "response.content_part.added",
    ]
    reasoning, message = events[-1]["response"]["output"]
    # Codex shows the summary and sends it back with the next request; ``summary`` is required of the item.
    assert reasoning == {"id": reasoning["id"], "type": "reasoning", "summary": [{"type": "summary_text", "text": "I should read."}]}
    assert reasoning["id"].startswith("rs_") and message["content"][0]["text"] == "Reading."
    assert [event["output_index"] for event in events if event["type"] == "response.output_item.added"] == [0, 1]
    assert events[2]["item"] == {"id": reasoning["id"], "type": "reasoning", "summary": []}


def test_reasoning_under_the_other_field_name_is_read_too():
    events = _run([_chunk({"reasoning": "Thinking."}), _chunk({"content": "Done."}, "stop")])

    assert [item["type"] for item in events[-1]["response"]["output"]] == ["reasoning", "message"]


def test_parallel_tool_calls_stay_open_until_the_turn_ends_so_their_arguments_may_interleave():
    names = ToolNames(namespaced={"multi_agent_v1__spawn_agent": ("multi_agent_v1", "spawn_agent")})
    events = _run(
        [
            _chunk({"content": "Let me look."}),
            _chunk(_call(0, '{"cmd":', "exec_command", "call_9")),
            _chunk(_call(1, "", "multi_agent_v1__spawn_agent", "call_10")),
            _chunk(_call(0, ' "ls"}')),
            _chunk(_call(1, '{"message": "go"}')),
            _chunk({}, "tool_calls"),
        ],
        names=names,
    )

    message, first, second = events[-1]["response"]["output"]
    assert first == {"id": first["id"], "type": "function_call", "status": "completed", "call_id": "call_9", "name": "exec_command", "arguments": '{"cmd": "ls"}'}
    # The flattened name is a namespace and a name again.
    assert second == {"id": second["id"], "type": "function_call", "status": "completed", "call_id": "call_10", "name": "spawn_agent", "arguments": '{"message": "go"}', "namespace": "multi_agent_v1"}
    assert first["id"].startswith("fc_") and first["id"] != second["id"]
    # The text is complete before the first call is announced.
    kinds = _kinds(events)
    assert kinds.index("response.output_text.done") < kinds.index("response.function_call_arguments.delta")
    deltas = [(event["output_index"], event["delta"]) for event in events if event["type"] == "response.function_call_arguments.delta"]
    assert deltas == [(1, '{"cmd":'), (1, ' "ls"}'), (2, '{"message": "go"}')]
    done = [(event["output_index"], event["item"]["type"]) for event in events if event["type"] == "response.output_item.done"]
    assert done == [(0, "message"), (1, "function_call"), (2, "function_call")]
    added = [event for event in events if event["type"] == "response.output_item.added"]
    assert [event["output_index"] for event in added] == [0, 1, 2] and added[2]["item"] == {**second, "status": "in_progress", "arguments": ""}
    assert [event["sequence_number"] for event in events] == list(range(len(events)))


def test_tool_calls_without_an_index_are_told_apart_by_their_ids():
    events = _run([_chunk(_call(None, '{"cmd":', "exec_command", "call_1")), _chunk(_call(None, ' "a"}')), _chunk(_call(None, '{"cmd": "b"}', "exec_command", "call_2")), _chunk({}, "stop")])

    assert [(item["call_id"], item["arguments"]) for item in events[-1]["response"]["output"]] == [("call_1", '{"cmd": "a"}'), ("call_2", '{"cmd": "b"}')]


def test_a_call_without_arguments_is_given_an_empty_object_and_a_call_without_an_id_gets_one():
    events = _run([_chunk({"tool_calls": [{"index": 0, "type": "function", "function": {"name": "get_goal", "arguments": ""}}]}), _chunk({}, "tool_calls")])

    (call,) = events[-1]["response"]["output"]
    assert call["arguments"] == "{}" and call["call_id"].startswith("call_")
    assert [event["delta"] for event in events if event["type"] == "response.function_call_arguments.delta"] == ["{}"]


def test_a_custom_tool_is_called_with_its_free_form_input():
    events = _run(
        [_chunk(_call(0, '{"content": "*** Begin', "apply_patch", "call_3")), _chunk(_call(0, ' Patch"}')), _chunk({}, "tool_calls")],
        names=ToolNames(custom=frozenset({"apply_patch"})),
    )

    (call,) = events[-1]["response"]["output"]
    assert call == {"id": call["id"], "type": "custom_tool_call", "status": "completed", "call_id": "call_3", "name": "apply_patch", "input": "*** Begin Patch"}
    assert call["id"].startswith("ctc_")
    assert _kinds(events)[2:6] == ["response.output_item.added", "response.custom_tool_call_input.delta", "response.custom_tool_call_input.done", "response.output_item.done"]


def test_a_refusal_is_a_refusal_part_of_the_message():
    events = _run([_chunk({"refusal": "I cannot "}), _chunk({"refusal": "help."}, "stop")])

    (message,) = events[-1]["response"]["output"]
    assert message["content"] == [{"type": "refusal", "refusal": "I cannot help."}]
    assert _kinds(events)[3:8] == ["response.content_part.added", "response.refusal.delta", "response.refusal.delta", "response.refusal.done", "response.content_part.done"]


@pytest.mark.parametrize(("finish", "reason"), [("length", "max_output_tokens"), ("content_filter", "content_filter")])
def test_an_answer_the_service_cut_off_is_incomplete(finish, reason):
    events = _run([_chunk({"content": "partial"}), _chunk({}, finish)])

    final = events[-1]
    assert final["type"] == "response.incomplete"
    assert (final["response"]["status"], final["response"]["incomplete_details"], final["response"]["completed_at"]) == ("incomplete", {"reason": reason}, None)
    assert final["response"]["output"][0]["status"] == "incomplete"


def test_a_stream_that_ends_without_the_turn_having_ended_has_failed():
    events = _run([_chunk({"content": "partial answer that never"})], done=False)

    final = events[-1]
    assert final["type"] == "response.failed" and _kinds(events).count("response.failed") == 1
    assert (final["response"]["status"], final["response"]["error"]) == ("failed", {"code": "server_error", "message": CUT_SHORT})
    # What was never finished is not handed over as if it were.
    assert final["response"]["output"] == [] and "response.output_item.done" not in _kinds(events)


def test_a_service_that_ends_with_done_and_names_no_reason_has_completed():
    events = _run([_chunk({"content": "pong"})], done=True)

    assert events[-1]["type"] == "response.completed" and events[-1]["response"]["output"][0]["content"][0]["text"] == "pong"


def test_an_answer_without_reported_usage_says_so():
    events = _run([_chunk({"content": "pong"}, "stop")])

    assert events[-1]["response"]["usage"] is None


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (_CHAT_USAGE, _USAGE),
        # DeepSeek's name for cached input.
        (
            {"prompt_tokens": 10, "completion_tokens": 2, "prompt_cache_hit_tokens": 8},
            {"input_tokens": 10, "input_tokens_details": {"cached_tokens": 8}, "output_tokens": 2, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 12},
        ),
        ({"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}, None),
        (None, None),
    ],
)
def test_usage_is_reported_in_the_responses_apis_names(usage, expected):
    assert usage_fields(usage) == expected


def test_a_complete_answer_is_the_same_object_as_a_streamed_one():
    message = {
        "role": "assistant",
        "content": "Let me look.",
        "reasoning_content": "I should read.",
        "tool_calls": [
            {"id": "call_9", "type": "function", "function": {"name": "exec_command", "arguments": '{"cmd": "ls"}'}},
            {"id": "call_10", "type": "function", "function": {"name": "exec_command", "arguments": "{}"}},
        ],
    }
    whole = response_object({"choices": [{"message": message, "finish_reason": "tool_calls"}], "usage": _CHAT_USAGE}, {"model": "bridged"})
    streamed = _run(
        [
            _chunk({"reasoning_content": "I should read."}),
            _chunk({"content": "Let me look."}),
            _chunk(_call(0, '{"cmd": "ls"}', "exec_command", "call_9")),
            _chunk(_call(1, "{}", "exec_command", "call_10")),
            _chunk({}, "tool_calls"),
            {"choices": [], "usage": _CHAT_USAGE},
        ]
    )[-1]["response"]

    def shape(response: dict[str, Any]) -> dict[str, Any]:
        return {**response, "id": "", "created_at": 0, "completed_at": 0, "output": [{**item, "id": ""} for item in response["output"]]}

    assert shape(whole) == shape(streamed)
    assert [item["type"] for item in whole["output"]] == ["reasoning", "message", "function_call", "function_call"] and whole["usage"] == _USAGE


@pytest.mark.parametrize("completion", [None, {}, {"choices": []}, {"choices": [{"text": "legacy"}]}, {"error": {"message": "no"}}])
def test_what_is_not_a_chat_completion_is_not_turned_into_a_response(completion):
    with pytest.raises(ValueError):
        response_object(completion, {"model": "bridged"})


# -- through the data plane -------------------------------------------------------------------------------------------


def _serving(gateway: Gateway, name: str = "bridged", model_id: str = BRIDGED_ID, host: str = "chat.test", factory: str = "DeepSeek", **target: Any) -> ResolvedModel:
    resolved = ResolvedModel(model_id, name, "chat", UpstreamTarget(model_id, factory, "chat-upstream", f"https://{host}/v1", "upstream-key", **target))
    gateway.store.models[name] = resolved
    caller = gateway.store.caller
    gateway.store.caller = caller.__class__(**{**{field: getattr(caller, field) for field in caller.__dataclass_fields__}, "allow_all_models": True})
    return resolved


def _chat_completion(request: httpx.Request) -> httpx.Response:
    message = {"role": "assistant", "content": "pong", "reasoning_content": "Easy."}
    return httpx.Response(
        200, json={"id": "chatcmpl-1", "object": "chat.completion", "model": "chat-upstream", "choices": [{"index": 0, "message": message, "finish_reason": "stop"}], "usage": _CHAT_USAGE}
    )


def _chat_stream(request: httpx.Request) -> httpx.Response:
    chunks = [_chunk({"role": "assistant", "content": ""}), _chunk({"content": "po"}), _chunk({"content": "ng"}), _chunk({}, "stop"), {"choices": [], "usage": _CHAT_USAGE}]
    return httpx.Response(200, headers=_SSE, stream=Chunks(_sse(chunks)))


_NATIVE_ANSWER = {"id": "resp_native", "object": "response", "status": "completed", "model": "native-upstream", "output": [], "usage": _USAGE}


def test_a_model_without_the_responses_api_is_asked_over_chat_completions():
    gateway = Gateway(_chat_completion)
    _serving(gateway)

    response = gateway.call("POST", RESPONSES, headers=AUTH, json={"model": "bridged", "instructions": "be brief", "input": "ping", "user": "job-7"})

    sent = gateway.upstream_requests[0]
    assert (str(sent.url), sent.headers["authorization"]) == ("https://chat.test/v1/chat/completions", "Bearer upstream-key")
    assert gateway.upstream_json() == {"model": "chat-upstream", "messages": [{"role": "system", "content": "be brief"}, {"role": "user", "content": "ping"}], "user": "job-7"}
    answer = response.json()
    assert (response.status_code, answer["object"], answer["status"], answer["model"], answer["instructions"]) == (200, "response", "completed", "bridged", "be brief")
    assert [(item["type"], (item.get("summary") or item.get("content"))[0]["text"]) for item in answer["output"]] == [("reasoning", "Easy."), ("message", "pong")]
    assert answer["usage"] == _USAGE and open_responses.complete(dict(answer), {}) is False
    entry = gateway.only_record()
    assert (entry.endpoint, entry.model, entry.upstream_model_name, entry.end_user, entry.status_code, entry.stream) == ("responses", "bridged", "chat-upstream", "job-7", 200, False)
    assert (entry.usage.prompt_tokens, entry.usage.completion_tokens, entry.usage.total_tokens, entry.usage.cache_read_tokens, entry.usage.source) == (1200, 30, 1230, 1000, "reported")


def test_a_bridged_stream_is_a_responses_stream_and_is_logged_with_the_upstreams_usage():
    gateway = Gateway(_chat_stream)
    _serving(gateway)

    response = gateway.call("POST", "/codex/v1/responses", headers=AUTH, json={"model": "bridged", "input": "ping", "stream": True})

    assert gateway.upstream_json()["stream_options"] == {"include_usage": True} and gateway.upstream_requests[0].url.path == "/v1/chat/completions"
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _read(response.content)
    assert _kinds(events)[:3] == ["response.created", "response.in_progress", "response.output_item.added"] and _kinds(events)[-1] == "response.completed"
    assert [event["sequence_number"] for event in events] == list(range(len(events)))
    assert events[-1]["response"]["output"][0]["content"][0]["text"] == "pong" and events[-1]["response"]["usage"] == _USAGE
    # No chat-completions chunk, and no ``[DONE]``, reaches a Responses caller.
    assert b"chat.completion.chunk" not in response.content and b"[DONE]" not in response.content
    entry = gateway.only_record()
    assert (entry.stream, entry.status_code, entry.error_type, entry.usage.total_tokens, entry.usage.cache_read_tokens) == (True, 200, None, 1230, 1000)
    assert entry.first_token_ms is not None


def test_a_bridged_stream_that_breaks_ends_with_response_failed_and_is_logged_as_broken():
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _sse([_chunk({"content": "partial"})], done=False)[0]
            raise httpx.ReadError("the service closed the stream")

    gateway = Gateway(lambda request: httpx.Response(200, headers=_SSE, stream=Broken()))
    _serving(gateway)

    response = gateway.call("POST", RESPONSES, headers=AUTH, json={"model": "bridged", "input": "ping", "stream": True})

    events = _read(response.content)
    assert _kinds(events)[-1] == "response.failed" and _kinds(events).count("response.failed") == 1
    assert events[-1]["response"]["id"] == events[0]["response"]["id"]
    assert events[-1]["response"]["error"] == {"code": "server_error", "message": "The model service could not be reached."}
    entry = gateway.only_record()
    assert (entry.status_code, entry.error_type, entry.error_code) == (200, "upstream_error", "upstream_stream_error")


def test_a_service_that_reports_a_failure_inside_its_stream_fails_the_response_with_its_words():
    stream = [*_sse([_chunk({"content": "par"})], done=False), b'data: {"error": {"message": "Output data may contain inappropriate content.", "code": "data_inspection_failed"}}\n\n']
    gateway = Gateway(lambda request: httpx.Response(200, headers=_SSE, stream=Chunks(stream)))
    _serving(gateway)

    events = _read(gateway.call("POST", RESPONSES, headers=AUTH, json={"model": "bridged", "input": "ping", "stream": True}).content)

    assert events[-1]["type"] == "response.failed" and events[-1]["response"]["error"]["message"] == "Output data may contain inappropriate content."


def test_the_services_refusal_reaches_a_responses_caller_and_an_input_too_long_under_the_code_codex_acts_on():
    refusals = iter(
        [
            {"message": "Invalid schema for function 'exec_command'.", "type": "invalid_request_error", "param": "tools", "code": "invalid_function_parameters"},
            {"message": "<400> InternalError.Algo.InvalidParameter: Range of input length should be [1, 129024]", "type": "invalid_request_error", "param": None, "code": "invalid_parameter_error"},
        ]
    )
    gateway = Gateway(lambda request: httpx.Response(400, json={"error": next(refusals)}))
    _serving(gateway)

    rejected = gateway.call("POST", RESPONSES, headers=AUTH, json={"model": "bridged", "input": "ping", "stream": True})
    too_long = gateway.call("POST", RESPONSES, headers=AUTH, json={"model": "bridged", "input": "ping", "stream": True})

    assert (rejected.status_code, rejected.json()["error"]["code"], rejected.json()["error"]["param"]) == (400, "invalid_function_parameters", "tools")
    assert (too_long.status_code, too_long.json()["error"]["code"]) == (400, "context_length_exceeded")
    assert [entry.error_code for entry in gateway.store.records] == ["invalid_function_parameters", "context_length_exceeded"]


def test_an_answer_that_is_not_a_chat_completion_is_an_upstream_error():
    gateway = Gateway(lambda request: httpx.Response(200, json={"choices": []}))
    _serving(gateway)

    response = gateway.call("POST", RESPONSES, headers=AUTH, json={"model": "bridged", "input": "ping"})

    assert (response.status_code, response.json()["error"]["code"]) == (502, "upstream_error")


def test_deployments_that_have_the_api_are_asked_first_and_the_bridge_answers_when_they_fail():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "native.test":
            return httpx.Response(200, json=_NATIVE_ANSWER) if handler.native_up else httpx.Response(500, json={"error": {"message": "down"}})
        return _chat_completion(request)

    handler.native_up = True
    gateway = Gateway(handler, num_retries=1)
    bridged = _serving(gateway)
    native = ResolvedModel(NATIVE_ID, "bridged", "chat", UpstreamTarget(NATIVE_ID, "VLLM", "native-upstream", "https://native.test/v1", "upstream-key", responses=True), order=2)
    # The owner's order puts the deployment without the API first; on this endpoint the one that has it goes first all the same.
    gateway.store.models["bridged"] = [ResolvedModel(bridged.model_id, bridged.name, "chat", bridged.upstream, order=1), native]
    request = {"model": "bridged", "input": [{"role": "user", "content": "ping"}], "tools": [_SEARCH]}

    relayed = gateway.call("POST", RESPONSES, headers=AUTH, json=request)
    handler.native_up = False
    answered_by_the_bridge = gateway.call("POST", RESPONSES, headers=AUTH, json=request)

    assert relayed.json()["id"] == "resp_native" and json.loads(gateway.upstream_requests[0].content) == {**request, "model": "native-upstream"}
    assert [(sent.url.host, sent.url.path) for sent in gateway.upstream_requests[1:]] == [("native.test", "/v1/responses"), ("chat.test", "/v1/chat/completions")]
    assert answered_by_the_bridge.json()["output"][-1]["content"][0]["text"] == "pong"
    assert [attempt.status_code for attempt in gateway.store.records[1].attempts] == [500, 200]
    assert gateway.store.records[1].upstream_model_id == BRIDGED_ID


def test_a_server_that_turns_out_to_have_no_responses_api_is_asked_over_chat_completions_from_then_on():
    """Self-hosted servers differ: theirs is tried, and a 404 or 405 is the server saying it has none."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not Found"}) if request.url.path.endswith("/responses") else _chat_completion(request)

    gateway = Gateway(handler)
    _serving(gateway, factory="VLLM", responses=True)

    with TestClient(gateway.app) as client:
        first = client.post(RESPONSES, headers=AUTH, json={"model": "bridged", "input": "ping"})
        second = client.post(RESPONSES, headers=AUTH, json={"model": "bridged", "input": "ping"})

    assert (first.status_code, second.status_code) == (200, 200) and first.json()["output"][-1]["content"][0]["text"] == "pong"
    assert [sent.url.path for sent in gateway.upstream_requests] == ["/v1/responses", "/v1/chat/completions", "/v1/chat/completions"]
    # One deployment answered each request; finding its API missing is not a failed attempt.
    assert [[attempt.status_code for attempt in entry.attempts] for entry in gateway.store.records] == [[200], [200]]


def test_a_server_that_has_neither_api_gives_its_own_answer_and_is_tried_in_full_again():
    gateway = Gateway(lambda request: httpx.Response(404, json={"detail": "Not Found"}))
    _serving(gateway, factory="VLLM", responses=True)

    with TestClient(gateway.app) as client:
        first = client.post(RESPONSES, headers=AUTH, json={"model": "bridged", "input": "ping"})
        client.post(RESPONSES, headers=AUTH, json={"model": "bridged", "input": "ping"})

    assert (first.status_code, first.json()) == (404, {"detail": "Not Found"})
    assert [sent.url.path for sent in gateway.upstream_requests] == ["/v1/responses", "/v1/chat/completions"] * 2


def test_a_request_that_needs_stored_state_goes_only_to_a_deployment_that_keeps_it():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_NATIVE_ANSWER) if request.url.host == "native.test" else _chat_completion(request)

    gateway = Gateway(handler)
    bridged = _serving(gateway)
    _serving(gateway, name="both", model_id=BRIDGED_ID)
    native = ResolvedModel(NATIVE_ID, "both", "chat", UpstreamTarget(NATIVE_ID, "VLLM", "native-upstream", "https://native.test/v1", "upstream-key", responses=True))
    gateway.store.models["both"] = [ResolvedModel(bridged.model_id, "both", "chat", bridged.upstream), native]
    follow_up = {"input": "and then?", "previous_response_id": "resp_1"}

    refused = gateway.call("POST", RESPONSES, headers=AUTH, json={"model": "bridged", **follow_up})
    relayed = gateway.call("POST", RESPONSES, headers=AUTH, json={"model": "both", **follow_up})

    error = refused.json()["error"]
    assert (refused.status_code, error["code"], error["param"]) == (400, "stored_responses_unavailable", "previous_response_id")
    assert "Send the whole conversation as input" in error["message"]
    assert relayed.json()["id"] == "resp_native" and [sent.url.host for sent in gateway.upstream_requests] == ["native.test"]


def test_compaction_is_the_services_own_and_a_bridged_model_has_none():
    gateway = Gateway(_chat_completion)
    _serving(gateway)

    response = gateway.call("POST", "/v1/responses/compact", headers=AUTH, json={"model": "bridged", "input": [{"role": "user", "content": "long"}]})

    assert (response.status_code, response.json()["error"]["code"]) == (400, "compaction_unavailable")
    assert gateway.upstream_requests == []


def test_an_anthropic_protocol_model_is_not_served_on_responses():
    gateway = Gateway(_chat_completion)
    _serving(gateway, name="claude-default", dialect=ANTHROPIC)

    response = gateway.call("POST", RESPONSES, headers=AUTH, json={"model": "claude-default", "input": "hi"})

    assert (response.status_code, response.json()["error"]["code"]) == (400, "model_endpoint_mismatch")
    assert "/v1/messages" in response.json()["error"]["message"] and gateway.upstream_requests == []


def test_an_invalid_request_is_refused_before_any_service_is_called():
    gateway = Gateway(_chat_completion)
    _serving(gateway)

    response = gateway.call("POST", RESPONSES, headers=AUTH, json={"model": "bridged", "input": []})

    assert (response.status_code, response.json()["error"]["code"]) == (400, "invalid_responses_request")
    assert gateway.upstream_requests == []


def test_the_output_limit_goes_out_under_the_name_the_service_asks_for():
    """A GPT model behind a reseller without the Responses API refuses ``max_tokens``; what the gateway chose, it chooses again."""
    refusal = {
        "error": {"message": "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead.", "type": "invalid_request_error", "param": "max_tokens"}
    }
    gateway = Gateway(lambda request: httpx.Response(400, json=refusal) if "max_tokens" in json.loads(request.content) else _chat_completion(request))
    _serving(gateway, factory="OpenAI-API-Compatible")

    response = gateway.call("POST", RESPONSES, headers=AUTH, json={"model": "bridged", "input": "ping", "max_output_tokens": 256})

    assert response.status_code == 200 and response.json()["max_output_tokens"] == 256
    assert [("max_tokens" in json.loads(sent.content), json.loads(sent.content).get("max_completion_tokens")) for sent in gateway.upstream_requests] == [(True, None), (False, 256)]


# -- which models have the API ----------------------------------------------------------------------------------------


def _config(factory: str, model: str, base_url: str = "") -> dict[str, str]:
    return {"llm_factory": factory, "api_base": base_url, "llm_name": model, "api_key": "upstream-key"}


@pytest.mark.parametrize(
    ("factory", "model", "native"),
    [
        # Measured against DashScope on 2026-12-03 with Codex's own requests: the qwen3.5 family passes in full.
        ("Tongyi-Qianwen", "qwen3.5-flash", True),
        ("Tongyi-Qianwen", "qwen3.5-plus", True),
        ("Tongyi-Qianwen", "qwen3.5-122b-a10b", True),
        ("Tongyi-Qianwen", "Qwen3.5-Flash___OpenAI-API", True),
        # These refuse a follow-up with tool results, or are not served there at all.
        ("Tongyi-Qianwen", "qwen-plus", False),
        ("Tongyi-Qianwen", "qwen-flash", False),
        ("Tongyi-Qianwen", "qwen-max", False),
        ("Tongyi-Qianwen", "deepseek-v3.2", False),
        ("Tongyi-Qianwen", "Moonshot-Kimi-K2-Instruct", False),
        ("OpenAI", "gpt-6.1-terra", True),
        ("VLLM", "any-model", True),
        ("DeepSeek", "deepseek-chat", False),
    ],
)
def test_whether_a_service_has_the_responses_api_is_known_by_model(factory, model, native):
    upstream = upstream_from_config(_config(factory, model, "http://models.internal:8000" if factory == "VLLM" else ""), NATIVE_ID, "chat")

    assert upstream.responses is native


def test_every_openai_protocol_chat_model_is_callable_on_responses():
    assert chat_endpoints("DeepSeek") == chat_endpoints("Tongyi-Qianwen") == chat_endpoints("OpenAI") == ("chat.completions", "messages", "responses")
    assert (chat_endpoints("Anthropic"), chat_endpoints("Gemini")) == (("messages",), ())
