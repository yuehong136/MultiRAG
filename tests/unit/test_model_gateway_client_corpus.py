"""What real coding agents send, replayed through the data plane.

The requests under ``tests/fixtures/model_gateway/clients`` were captured from
the installed Claude Code and Codex by ``tests/manual/model_gateway_clients.py``
and reduced to their shape: field names, block types and tool schemas, with
every free text replaced by its length. The last section holds one test for
each defect those runs showed.
"""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from api.model_gateway.anthropic_stream import MessageStream
from tests.support.model_gateway_clients import CALLER_KEY, Exchange, Recorder, ScriptedUpstream, gateway_app, shape, shape_headers

CORPUS = Path(__file__).resolve().parents[1] / "fixtures" / "model_gateway" / "clients"
FILES = sorted(path for path in CORPUS.glob("*/*.json") if not path.name.startswith("tools-"))
CLAUDE_CODE = [path for path in FILES if path.parent.name.startswith("claude-code-")]
CODEX = [path for path in FILES if path.parent.name.startswith("codex-")]
# Codex calling a model whose service has no Responses API: the gateway asks it over chat completions.
CODEX_BRIDGED = [path for path in CODEX if path.stem.startswith("bridge-")]
CODEX_RELAYED = [path for path in CODEX if path not in CODEX_BRIDGED]
_FORWARDED = ("anthropic-version", "anthropic-beta", "user-agent", "content-type", "accept")


def _identifier(path: Path) -> str:
    return f"{path.parent.name}/{path.stem}"


def _load(path: Path) -> list[dict[str, Any]]:
    requests: list[dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))
    for request in requests:
        body = request["body"]
        if isinstance(body, dict) and isinstance(body.get("tools"), dict):
            body["tools"] = json.loads((path.parent / body["tools"]["$ref"]).read_text(encoding="utf-8"))
    return requests


def _replay(requests: list[dict[str, Any]], *, output_limit: int | None = None) -> tuple[list[httpx.Response], list[Exchange]]:
    """Send the captured requests in order; returns the answers and what reached the upstream."""
    recorder = Recorder()
    app = gateway_app(recorder, httpx.MockTransport(ScriptedUpstream(recorder, Path("."), output_limit=output_limit)), listed=("qwen-plus",))
    answers = []
    with TestClient(app) as client:
        for request in requests:
            headers = {name: value for name, value in request["headers"].items() if name in _FORWARDED} | {"authorization": f"Bearer {CALLER_KEY}"}
            url = request["path"] + (f"?{request['query']}" if request["query"] else "")
            answers.append(client.request(request["method"], url, headers=headers, json=request["body"]) if request["body"] is not None else client.request(request["method"], url, headers=headers))
    return answers, list(recorder.upstream)


def _upstream_bodies(path: Path) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Each model request of a capture with the body the upstream was sent for it."""
    requests = [request for request in _load(path) if request["method"] == "POST"]
    _answers, upstream = _replay(requests)
    assert len(upstream) == len(requests)
    return [(request["body"], exchange.body) for request, exchange in zip(requests, upstream, strict=True)]


def test_the_corpus_is_there() -> None:
    assert CLAUDE_CODE and CODEX_RELAYED and CODEX_BRIDGED


@pytest.mark.parametrize("path", FILES, ids=_identifier)
def test_every_captured_request_is_served(path: Path) -> None:
    requests = _load(path)

    answers, upstream = _replay(requests)

    assert [answer.status_code for answer in answers] == [200] * len(requests)
    assert len(upstream) == sum(1 for request in requests if request["method"] == "POST")


@pytest.mark.parametrize("path", CLAUDE_CODE, ids=_identifier)
def test_claude_code_requests_reach_the_upstream_as_chat_completions(path: Path) -> None:
    for sent, received in _upstream_bodies(path):
        messages = received["messages"]
        assert received["model"] == "scripted-upstream"
        # After a stream breaks, Claude Code asks again without streaming.
        assert received.get("stream", False) is sent.get("stream", False) and received.get("stream_options") == ({"include_usage": True} if sent.get("stream") else None)
        # Claude Code puts a system turn after the first user turn for models it does not know; the upstream gets one system message.
        assert [message["role"] for message in messages].count("system") == 1 and messages[0]["role"] == "system"
        assert {tool["type"] for tool in received["tools"]} == {"function"} and len(received["tools"]) == len(sent["tools"])
        called = {call["id"] for message in messages if message["role"] == "assistant" for call in message.get("tool_calls") or []}
        assert {message["tool_call_id"] for message in messages if message["role"] == "tool"} <= called
        for field in ("thinking", "output_config", "context_management", "metadata"):
            assert field not in received


@pytest.mark.parametrize("path", [path for path in CLAUDE_CODE if path.stem.startswith("named-")], ids=_identifier)
def test_cache_marks_do_not_reach_an_openai_upstream(path: Path) -> None:
    for sent, received in _upstream_bodies(path):
        assert '"cache_control"' in json.dumps(sent) and '"cache_control"' not in json.dumps(received)


@pytest.mark.parametrize("path", CODEX_RELAYED, ids=_identifier)
def test_codex_requests_are_passed_through_with_only_the_model_renamed(path: Path) -> None:
    for sent, received in _upstream_bodies(path):
        assert received == {**sent, "model": "scripted-upstream"}


@pytest.mark.parametrize("path", CODEX_BRIDGED, ids=_identifier)
def test_codex_requests_for_a_model_without_the_responses_api_reach_the_upstream_as_chat_completions(path: Path) -> None:
    requests = [request for request in _load(path) if request["method"] == "POST"]
    _answers, upstream = _replay(requests)

    assert [exchange.path for exchange in upstream] == ["/v1/chat/completions"] * len(requests)
    for request, exchange in zip(requests, upstream, strict=True):
        sent, received = request["body"], exchange.body
        messages = received["messages"]
        roles = [message["role"] for message in messages]
        assert (received["model"], received["stream"], received["stream_options"]) == ("scripted-upstream", True, {"include_usage": True})
        # Codex writes its instructions as developer turns; a chat-completions service gets one system message.
        assert {item["role"] for item in sent["input"] if item["type"] == "message"} >= {"developer", "user"}
        assert roles[0] == "system" and roles.count("system") == 1 and "developer" not in roles
        names = [tool["function"]["name"] for tool in received.get("tools", [])]
        declared = {tool["type"] for tool in sent["tools"]}
        if names:
            # Functions as they are, a namespace's members under its name, and no tool only a Responses service runs.
            assert declared >= {"function", "namespace", "web_search"} and {tool["type"] for tool in received["tools"]} == {"function"}
            assert "exec_command" in names and "multi_agent_v1__spawn_agent" in names and not any("web_search" in name for name in names)
        called = [call["id"] for message in messages if message["role"] == "assistant" for call in message.get("tool_calls") or []]
        assert [message["tool_call_id"] for message in messages if message["role"] == "tool"] == called
        assert called == [item["call_id"] for item in sent["input"] if item["type"] == "function_call"]
        # Nothing of the Responses API is left for the service to refuse.
        assert not {"input", "instructions", "store", "include", "prompt_cache_key", "client_metadata", "reasoning", "max_output_tokens"} & set(received)


def test_model_discovery_gets_anthropics_page() -> None:
    (discovery,) = [request for request in _load(_capture("discovery-text")) if request["method"] == "GET"]

    (answer,), upstream = _replay([discovery])

    assert (discovery["path"], discovery["query"]) == ("/v1/models", "limit=1000") and upstream == []
    assert answer.json()["data"][0]["type"] == "model" and answer.json()["has_more"] is False


def test_on_its_own_base_url_claude_code_discovers_models_and_calls_them_as_listed() -> None:
    requests = _load(_capture("surface-text"))

    answers, upstream = _replay(requests)

    assert [(request["method"], request["path"], request["query"]) for request in requests] == [("GET", "/claude-code/v1/models", "limit=1000"), ("POST", "/claude-code/v1/messages", "beta=true")]
    assert answers[0].json()["data"][0]["id"] == "claude-code/qwen-plus"
    # The picker's spelling is what Claude Code then sends; the upstream is asked for the model itself.
    assert requests[1]["body"]["model"] == "claude-code/qwen-plus" and [exchange.body["model"] for exchange in upstream] == ["scripted-upstream"]


def test_on_its_own_base_url_codex_asks_for_the_catalog_and_then_talks_responses() -> None:
    (path,) = [path for path in CODEX if path.stem == "surface-text"]
    requests = _load(path)

    answers, upstream = _replay(requests)

    # Codex names its release when it asks; with the catalog in hand it sends a reasoning effort of its own accord.
    assert [(request["method"], request["path"]) for request in requests] == [("GET", "/codex/v1/models"), ("POST", "/codex/v1/responses")]
    assert requests[0]["query"].startswith("client_version=") and requests[1]["body"]["reasoning"]["effort"] == "medium"
    assert [answer.status_code for answer in answers] == [200, 200] and [model["slug"] for model in answers[0].json()["models"]] == ["qwen-plus"]
    assert [exchange.path for exchange in upstream] == ["/v1/responses"]


def test_captures_keep_structure_and_drop_text() -> None:
    body = {
        "model": "qwen-plus",
        "system": [
            {"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.334.221; cc_entrypoint=sdk-cli;"},
            {"type": "text", "text": "You are a coding agent.", "cache_control": {"type": "ephemeral"}},
        ],
        "messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "C:\\Users\\someone\\notes.txt holds the token"}]}],
        "tools": [
            {
                "name": "Read",
                "description": "Reads a file from disk.",
                "input_schema": {"type": "object", "properties": {"file_path": {"type": "string", "description": "Absolute path"}}, "required": ["file_path"]},
            }
        ],
        "metadata": {"user_id": '{"device_id":"' + "ab" * 32 + '"}'},
    }

    shaped = shape(body)

    assert shaped["system"] == [
        {"type": "text", "text": "x-anthropic-billing-header: cc_version=<value>; cc_entrypoint=<value>;"},
        {"type": "text", "text": "<23 chars>", "cache_control": {"type": "ephemeral"}},
    ]
    assert shaped["messages"][0]["content"][0] == {"type": "tool_result", "tool_use_id": "call_1", "content": "<42 chars>"}
    assert shaped["tools"][0] == {
        "name": "Read",
        "description": "<23 chars>",
        "input_schema": {"type": "object", "properties": {"file_path": {"type": "string", "description": "<13 chars>"}}, "required": ["file_path"]},
    }
    assert shaped["metadata"] == {"user_id": "<80 chars>"}
    assert shape_headers({"authorization": "Bearer secret", "x-claude-code-session-id": "fa2dc8e7-cc0a-4795-9faa-103cc878f3c4", "cookie": "a=b"}) == {
        "authorization": "<credential>",
        "x-claude-code-session-id": "<uuid>",
    }


# -- defects the real clients showed --------------------------------------------------------------------------------


def _capture(name: str) -> Path:
    (path,) = [path for path in CLAUDE_CODE if path.stem == name]
    return path


def test_the_thinking_setting_reaches_the_upstream() -> None:
    sent, received = _upstream_bodies(_capture("named-text"))[0]

    assert sent["thinking"]["type"] == "adaptive" and sent["output_config"] == {"effort": "high"}
    assert received["reasoning_effort"] == "high"


def test_thinking_of_a_tool_turn_is_sent_back_to_the_upstream() -> None:
    sent, received = _upstream_bodies(_capture("named-think"))[1]

    assert [block["type"] for message in sent["messages"] if message["role"] == "assistant" for block in message["content"]] == ["thinking", "tool_use"]
    (assistant,) = [message for message in received["messages"] if message["role"] == "assistant"]
    assert assistant["reasoning_content"]


def test_an_image_a_tool_returned_is_not_put_into_the_tool_message() -> None:
    _sent, received = _upstream_bodies(_capture("named-image"))[1]

    (tool,) = [message for message in received["messages"] if message["role"] == "tool"]
    assert "image" not in json.dumps(tool["content"])
    assert any(part.get("type") == "image_url" for message in received["messages"] if message["role"] == "user" and isinstance(message["content"], list) for part in message["content"])


def test_cache_marks_do_not_reach_an_openai_upstream_under_a_claude_like_name() -> None:
    sent, received = _upstream_bodies(_capture("default-text"))[0]

    assert sent["model"].startswith("claude-") and '"cache_control"' not in json.dumps(received)


def test_the_attribution_block_is_not_forwarded() -> None:
    sent, received = _upstream_bodies(_capture("named-text"))[0]

    assert sent["system"][0]["text"].startswith("x-anthropic-billing-header:")
    assert "x-anthropic-billing-header" not in json.dumps(received["messages"][0])


def test_the_clients_device_identity_is_not_sent_upstream_as_user() -> None:
    request = _load(_capture("named-text"))[0]
    request["body"]["metadata"] = {"user_id": json.dumps({"device_id": "ab" * 32, "account_uuid": "", "session_id": "fa2dc8e7-cc0a-4795-9faa-103cc878f3c4"})}

    _answers, upstream = _replay([request])

    assert "device_id" not in str(upstream[0].body.get("user", ""))


def test_the_output_limit_claude_code_asks_for_is_cut_to_what_the_service_says_the_model_takes() -> None:
    """Under its own model names Claude Code asks for 128000 output tokens; DashScope's models take 65536."""
    request = _load(_capture("default-text"))[0]

    answers, upstream = _replay([request, request], output_limit=65536)

    assert request["body"]["max_tokens"] == 128000 and [answer.status_code for answer in answers] == [200, 200]
    # Refused once, asked again within the limit, and never asked beyond it again.
    assert [(exchange.status, exchange.body["max_tokens"]) for exchange in upstream] == [(400, 128000), (200, 65536), (200, 65536)]


def test_streamed_tool_calls_without_an_index_stay_separate() -> None:
    stream = MessageStream("qwen-plus", {})
    events = []
    for name, arguments in (("call_1", '{"file_path": "a"}'), ("call_2", '{"file_path": "b"}')):
        events += stream.feed({"choices": [{"delta": {"tool_calls": [{"id": name, "type": "function", "function": {"name": "Read", "arguments": arguments}}]}}]})
    events += stream.feed({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
    events += stream.finish()

    assert [event["content_block"]["id"] for event in events if event["type"] == "content_block_start"] == ["call_1", "call_2"]
    deltas = [(event["index"], event["delta"]["partial_json"]) for event in events if event["type"] == "content_block_delta"]
    assert deltas == [(0, '{"file_path": "a"}'), (1, '{"file_path": "b"}')]


def test_a_turn_that_calls_tools_stops_for_them_whatever_the_service_called_its_end() -> None:
    """Some services end a tool-calling turn with "stop"; a Messages client runs the tools only on "tool_use"."""
    stream = MessageStream("qwen-plus", {})
    events = list(stream.feed({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "Read", "arguments": "{}"}}]}}]}))
    events += stream.feed({"choices": [{"delta": {}, "finish_reason": "stop"}]})
    events += stream.finish()

    assert [event["delta"]["stop_reason"] for event in events if event["type"] == "message_delta"] == ["tool_use"]


def test_a_broken_responses_stream_ends_with_response_failed() -> None:
    """Codex ignores a bare error event and reports only a closed stream; from response.failed it shows the reason."""
    request = _load(CODEX_RELAYED[0])[0]
    request["body"]["input"] = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "[[gw:cut]]"}]}]

    (answer,), _upstream = _replay([request])

    (last,) = [json.loads(line[5:]) for line in answer.text.splitlines() if line.startswith("data:") and '"response.failed"' in line]
    assert answer.text.rstrip().splitlines()[-2] == "event: response.failed"
    assert last["response"]["status"] == "failed" and last["response"]["error"] == {"code": "server_error", "message": "The model service could not be reached."}


def test_an_input_too_long_refusal_reaches_codex_under_the_code_it_acts_on() -> None:
    request = _load(CODEX_RELAYED[0])[0]
    for marker, code in (("[[gw:overflow-range]]", "context_length_exceeded"), ("[[gw:overflow]]", "context_length_exceeded")):
        request["body"]["input"] = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": marker}]}]

        (answer,), _upstream = _replay([request])

        assert answer.status_code == 400 and answer.json()["error"]["code"] == code
        assert "input length" in answer.json()["error"]["message"] or "context length" in answer.json()["error"]["message"]


# -- through the bridge: what real Codex sends a model without the Responses API, and gets back ------------------------


def _bridged(name: str) -> list[dict[str, Any]]:
    (path,) = [path for path in CODEX_BRIDGED if path.stem == f"bridge-{name}"]
    return [request for request in _load(path) if request["method"] == "POST"]


def _events(answer: httpx.Response) -> list[dict[str, Any]]:
    return [json.loads(line[5:]) for line in answer.text.splitlines() if line.startswith("data:")]


def test_the_reasoning_effort_the_catalog_made_codex_send_reaches_the_upstream() -> None:
    (request,) = _bridged("text")

    _answers, upstream = _replay([request])

    assert request["body"]["reasoning"] == {"effort": "medium", "summary": "auto"}
    assert upstream[0].body["reasoning_effort"] == "medium"


def test_codex_sends_the_thinking_of_a_tool_turn_back_and_the_upstream_gets_it_as_reasoning_content() -> None:
    first, second = _bridged("think")

    _answers, upstream = _replay([first, second])

    # The reasoning item came back from Codex with the summary the gateway gave it.
    (reasoning,) = [item for item in second["body"]["input"] if item["type"] == "reasoning"]
    assert [part["type"] for part in reasoning["summary"]] == ["summary_text"]
    (assistant,) = [message for message in upstream[1].body["messages"] if message["role"] == "assistant"]
    assert assistant["reasoning_content"] and [call["function"]["name"] for call in assistant["tool_calls"]] == ["exec_command"]


@pytest.mark.parametrize("scenario", ["parallel", "parallel-noindex"])
def test_two_tool_calls_of_one_turn_go_back_as_one_assistant_message_with_both_results_after_it(scenario: str) -> None:
    _first, second = _bridged(scenario)

    _answers, upstream = _replay([second])

    roles = [message["role"] for message in upstream[0].body["messages"]]
    assert roles[-3:] == ["assistant", "tool", "tool"]
    assert len(upstream[0].body["messages"][-3]["tool_calls"]) == 2


def test_a_bridged_answer_reaches_codex_as_a_responses_stream() -> None:
    (request,) = _bridged("text")

    (answer,), _upstream = _replay([request])

    events = _events(answer)
    kinds = [event["type"] for event in events]
    assert kinds[:2] == ["response.created", "response.in_progress"] and kinds[-1] == "response.completed"
    assert [event["sequence_number"] for event in events] == list(range(len(events)))
    final = events[-1]["response"]
    assert (final["model"], final["status"], final["store"]) == ("chat-only", "completed", False)
    assert final["output"][0]["content"][0]["text"] == "ok"
    # The scripted service reports 1,000 of its 1,200 input tokens as read from its cache.
    assert final["usage"]["input_tokens_details"] == {"cached_tokens": 1000}


def test_a_broken_bridged_stream_ends_with_response_failed() -> None:
    (request,) = _bridged("text")
    request["body"]["input"] = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "[[gw:cut]]"}]}]

    (answer,), _upstream = _replay([request])

    events = _events(answer)
    assert [event["type"] for event in events].count("response.failed") == 1 and events[-1]["type"] == "response.failed"
    assert events[-1]["response"]["error"] == {"code": "server_error", "message": "The model service could not be reached."}


def test_an_input_too_long_refusal_of_a_chat_service_reaches_codex_under_the_code_it_acts_on() -> None:
    (request,) = _bridged("text")
    request["body"]["input"] = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "[[gw:overflow-range]]"}]}]

    (answer,), _upstream = _replay([request])

    assert answer.status_code == 400 and answer.json()["error"]["code"] == "context_length_exceeded"
