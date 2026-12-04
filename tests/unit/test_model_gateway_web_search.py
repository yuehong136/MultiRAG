"""Web searches the gateway runs for a caller's model: the request it sends, the turn it builds, the search itself."""

import json
from typing import Any, get_args

import httpx
import pytest

from api.model_gateway import web_search
from api.model_gateway.catalog import ANTHROPIC, UpstreamTarget
from api.model_gateway.schemas import GatewaySettingsPatch, SearchProvider, WebSearchSettings
from api.model_gateway.store import ResolvedModel
from api.model_gateway.web_search import Hit, SearchFailed, SearchSettings, SearchTool
from tests.unit.test_model_gateway_relay import _SSE, AUTH, CHAT_ID, Chunks, Gateway

MESSAGES = "/v1/messages"
# What Claude Code 2.1.335 sends when its WebSearch tool runs: a request of its own with nothing but this tool.
_SEARCH_TOOL = {"type": "web_search_20250305", "name": "web_search", "max_uses": 8}
_ASK = {
    "model": "chat-default",
    "max_tokens": 1024,
    "system": [{"type": "text", "text": "You run a web search for another model. Search once, then reply with a brief summary of the results."}],
    "messages": [{"role": "user", "content": [{"type": "text", "text": "Perform a web search for the query: gateway conformance"}]}],
    "tools": [_SEARCH_TOOL],
    "tool_choice": {"type": "auto"},
}
_HITS = [Hit("Conformance suite", "https://example.org/suite", "The suite checks a gateway against the published API.", "2026-11-30"), Hit("Notes", "https://blog.example.com/notes", "Field notes.")]
_TAVILY = SearchSettings(provider="tavily", api_key="tvly-secret")


# --- what a caller declares and what the model is sent ----------------------------------------------------------------


def test_the_search_tool_is_found_by_its_type_in_any_of_anthropics_versions():
    later = {
        "type": "web_search_20260209",
        "name": "search_the_web",
        "max_uses": 50,
        "allowed_domains": ["Example.org", ""],
        "blocked_domains": ["spam.test"],
        "user_location": {"type": "approximate", "country": "DE"},
    }

    assert web_search.declared({"tools": [{"name": "Read", "input_schema": {}}, _SEARCH_TOOL]}) == SearchTool(name="web_search", max_uses=8)
    # A caller may ask for more searches than one turn is given.
    assert web_search.declared({"tools": [later]}) == SearchTool(name="search_the_web", max_uses=10, allowed_domains=("example.org",), blocked_domains=("spam.test",), country="DE")
    assert web_search.declared({"tools": [{"type": "web_search_20250305", "name": "web_search"}]}) == SearchTool(name="web_search", max_uses=5)


@pytest.mark.parametrize(
    "tools",
    [
        None,
        [],
        [{"name": "Read", "input_schema": {"type": "object"}}],
        # A caller's own tool that happens to be called web_search is the caller's to run.
        [{"name": "web_search", "input_schema": {"type": "object"}}],
        [{"type": "bash_20250124", "name": "bash"}],
    ],
)
def test_a_request_without_the_server_tool_is_none_of_this(tools):
    assert web_search.declared({"tools": tools}) is None


def test_the_model_is_given_a_function_tool_of_the_same_name_and_a_streamed_request():
    read = {"name": "Read", "description": "read a file", "input_schema": {"type": "object"}}

    request = web_search.prepare({**_ASK, "tools": [read, _SEARCH_TOOL]}, SearchTool(name="web_search"))

    assert request["tools"][0] == read
    assert (request["tools"][1]["name"], request["tools"][1]["input_schema"]["required"]) == ("web_search", ["query"])
    assert "type" not in request["tools"][1] and request["stream"] is True
    # The caller's request is left as it was.
    assert _ASK["tools"] == [_SEARCH_TOOL] and "stream" not in _ASK


def test_earlier_searches_are_sent_back_as_calls_and_results():
    sealed = web_search.result_content(_HITS)
    history = [
        {"role": "user", "content": "what is new?"},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Let me look."},
                {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "gateway conformance"}},
                {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1", "content": sealed},
                {"type": "text", "text": "A suite exists.", "citations": [{"type": "web_search_result_location", "url": "https://example.org/suite"}]},
            ],
        },
        {"role": "user", "content": [{"type": "text", "text": "and before that?"}]},
    ]

    messages = web_search.prepare({**_ASK, "messages": history}, SearchTool(name="web_search"))["messages"]

    assert [message["role"] for message in messages] == ["user", "assistant", "user", "assistant", "user"]
    assert messages[1]["content"] == [{"type": "text", "text": "Let me look."}, {"type": "tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "gateway conformance"}}]
    result = messages[2]["content"][0]
    assert (result["type"], result["tool_use_id"]) == ("tool_result", "srvtoolu_1")
    # What the gateway sealed into the result on the earlier turn is what the model reads again.
    assert result["content"] == (
        "[1] Conformance suite\nURL: https://example.org/suite\nPublished: 2026-11-30\nThe suite checks a gateway against the published API.\n\n[2] Notes\nURL: https://blog.example.com/notes\nField notes."
    )
    # Citations point into results by Anthropic's index; no other service takes them.
    assert messages[3]["content"] == [{"type": "text", "text": "A suite exists."}]
    assert messages[4] == history[2]


def test_a_result_that_ends_its_message_joins_the_callers_own_tool_results():
    history = [
        {"role": "user", "content": "check the file and the web"},
        {
            "role": "assistant",
            "content": [
                {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "x"}},
                {"type": "tool_use", "id": "toolu_read", "name": "Read", "input": {"file_path": "notes.txt"}},
                {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1", "content": {"type": "web_search_tool_result_error", "error_code": "unavailable"}},
            ],
        },
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_read", "content": "ZEBRA"}]},
    ]

    messages = web_search.prepare({**_ASK, "messages": history}, SearchTool(name="web_search"))["messages"]

    assert [message["role"] for message in messages] == ["user", "assistant", "user"]
    assert [block["type"] for block in messages[1]["content"]] == ["tool_use", "tool_use"]
    # Both calls of the one assistant message are answered in the one user message after it.
    answers = messages[2]["content"]
    assert [(block["tool_use_id"], block.get("is_error", False)) for block in answers] == [("srvtoolu_1", True), ("toolu_read", False)]
    assert "could not be run" in answers[0]["content"]


def test_results_sealed_by_anthropic_and_a_search_left_unanswered_still_make_a_valid_request():
    history = [
        {"role": "user", "content": "q"},
        {
            "role": "assistant",
            "content": [
                {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "a"}},
                {
                    "type": "web_search_tool_result",
                    "tool_use_id": "srvtoolu_1",
                    "content": [{"type": "web_search_result", "title": "Kept", "url": "https://example.org/a", "encrypted_content": "EqgfCioIARgB..."}],
                },
                {"type": "server_tool_use", "id": "srvtoolu_2", "name": "web_search", "input": {"query": "b"}},
            ],
        },
    ]

    messages = web_search.prepare({**_ASK, "messages": history}, SearchTool(name="web_search"))["messages"]

    assert [message["role"] for message in messages] == ["user", "assistant", "user", "assistant", "user"]
    # Only Anthropic can read what it sealed: the title and the address are what is left of that result.
    assert messages[2]["content"][0]["content"] == "[1] Kept\nURL: https://example.org/a"
    assert (messages[4]["content"][0]["tool_use_id"], messages[4]["content"][0]["is_error"]) == ("srvtoolu_2", True)


# --- a turn, against an upstream that is sent chat completions --------------------------------------------------------


def _chunk(delta: dict[str, Any], finish: str | None = None) -> bytes:
    return b"data: " + json.dumps({"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}).encode() + b"\n\n"


def _usage(prompt: int, completion: int, cached: int = 0) -> bytes:
    usage = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion, "prompt_tokens_details": {"cached_tokens": cached}}
    return b"data: " + json.dumps({"choices": [], "usage": usage}).encode() + b"\n\n"


def _calling(*calls: tuple[str, dict[str, Any]], said: str = "", usage: bytes = b"") -> list[bytes]:
    chunks = [_chunk({"role": "assistant", "content": ""})]
    if said:
        chunks.append(_chunk({"content": said}))
    for index, (name, arguments) in enumerate(calls):
        text = json.dumps(arguments)
        chunks.append(_chunk({"tool_calls": [{"index": index, "id": f"call_{index + 1}", "type": "function", "function": {"name": name, "arguments": text[:6]}}]}))
        chunks.append(_chunk({"tool_calls": [{"index": index, "function": {"arguments": text[6:]}}]}))
    return [*chunks, _chunk({}, "tool_calls"), usage or _usage(100, 12), b"data: [DONE]\n\n"]


def _saying(text: str, usage: bytes = b"") -> list[bytes]:
    return [_chunk({"role": "assistant", "content": ""}), _chunk({"content": text}), _chunk({}, "stop"), usage or _usage(180, 20, cached=90), b"data: [DONE]\n\n"]


class Model:
    """An upstream that answers each request with the next scripted turn."""

    def __init__(self, *turns: list[bytes] | httpx.Response) -> None:
        self._turns = list(turns)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        turn = self._turns.pop(0)
        return turn if isinstance(turn, httpx.Response) else httpx.Response(200, headers=_SSE, stream=Chunks(turn))


class Searches:
    """Stands in for the search service; ``None`` for a query fails it."""

    def __init__(self, hits: list[Hit] | None = None, failing: str = "") -> None:
        self.asked: list[tuple[SearchSettings, str, SearchTool]] = []
        self._hits, self._failing = _HITS if hits is None else hits, failing

    async def __call__(self, settings: SearchSettings, query: str, tool: SearchTool) -> list[Hit]:
        self.asked.append((settings, query, tool))
        if self._failing:
            raise SearchFailed(self._failing)
        return list(self._hits)


def _gateway(model: Model, searches: Searches | None = None, *, configured: bool = True) -> Gateway:
    gateway = Gateway(model, searcher=searches)
    gateway.store.search = _TAVILY if configured else None
    return gateway


def _events(response: httpx.Response) -> list[dict[str, Any]]:
    return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]


def _blocks(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return web_search.assemble(events)["content"]


def test_a_search_the_model_asks_for_is_run_here_and_the_caller_gets_one_message_as_anthropic_would_send_it():
    searches = Searches()
    gateway = _gateway(Model(_calling(("web_search", {"query": "gateway conformance"})), _saying("A suite exists.")), searches)

    response = gateway.call("POST", MESSAGES, headers=AUTH, json={**_ASK, "stream": True})

    events = _events(response)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    # One message: it starts once and stops once, and its blocks are numbered through both upstream answers.
    assert [event["type"] for event in events].count("message_start") == 1 and [event["type"] for event in events][-2:] == ["message_delta", "message_stop"]
    assert [event["index"] for event in events if event["type"] == "content_block_start"] == [0, 1, 2]
    used, result, text = _blocks(events)
    assert (used["type"], used["name"], used["input"], used["id"].startswith("srvtoolu_")) == ("server_tool_use", "web_search", {"query": "gateway conformance"}, True)
    assert (result["type"], result["tool_use_id"]) == ("web_search_tool_result", used["id"])
    assert [(item["type"], item["title"], item["url"], item["page_age"]) for item in result["content"]] == [
        ("web_search_result", "Conformance suite", "https://example.org/suite", "2026-11-30"),
        ("web_search_result", "Notes", "https://blog.example.com/notes", None),
    ]
    assert text == {"type": "text", "text": "A suite exists."}
    # The last event reports both answers' tokens, with cached input apart as Anthropic counts it, and the search.
    final = events[-2]
    assert final["delta"]["stop_reason"] == "end_turn"
    assert final["usage"] == {"input_tokens": 190, "output_tokens": 32, "cache_read_input_tokens": 90, "cache_creation_input_tokens": 0, "server_tool_use": {"web_search_requests": 1}}

    assert searches.asked == [(_TAVILY, "gateway conformance", SearchTool(name="web_search", max_uses=8))]
    first, second = (json.loads(request.content) for request in gateway.upstream_requests)
    # The model was offered a function, not Anthropic's server tool, and then given what the search found.
    assert first["tools"] == [
        {"type": "function", "function": {"name": "web_search", "description": first["tools"][0]["function"]["description"], "parameters": first["tools"][0]["function"]["parameters"]}}
    ]
    assert [message["role"] for message in second["messages"]] == ["system", "user", "assistant", "tool"]
    assert second["messages"][2]["tool_calls"][0]["function"] == {"name": "web_search", "arguments": '{"query": "gateway conformance"}'}
    assert second["messages"][3]["tool_call_id"] == "call_1" and second["messages"][3]["content"].startswith("[1] Conformance suite\nURL: https://example.org/suite")
    # One request, logged once, with what both answers used.
    record = gateway.only_record()
    assert (record.status_code, record.stream, record.usage.prompt_tokens, record.usage.completion_tokens, record.usage.cache_read_tokens) == (200, True, 280, 32, 90)
    # The search was the gateway's own, whatever the usage of the answers said.
    assert record.usage.details == {"web_search_requests": 1, "web_search_by": "gateway"} and record.first_token_ms is not None
    # Two answers of the one deployment are not a deployment tried and another one answering.
    assert [attempt.status_code for attempt in record.attempts] == [200]


def test_a_caller_that_does_not_stream_gets_the_same_message_whole():
    gateway = _gateway(Model(_calling(("web_search", {"query": "gateway conformance"})), _saying("A suite exists.")), Searches())

    response = gateway.call("POST", MESSAGES, headers=AUTH, json=_ASK)

    message = response.json()
    assert response.status_code == 200 and response.headers["content-type"] == "application/json"
    assert (message["type"], message["role"], message["stop_reason"]) == ("message", "assistant", "end_turn")
    assert [block["type"] for block in message["content"]] == ["server_tool_use", "web_search_tool_result", "text"]
    assert (message["content"][0]["input"], message["content"][2]) == ({"query": "gateway conformance"}, {"type": "text", "text": "A suite exists."})
    assert message["usage"]["server_tool_use"] == {"web_search_requests": 1} and message["usage"]["output_tokens"] == 32
    # The upstream is asked to stream either way: the turn is read as it comes.
    assert [json.loads(request.content)["stream"] for request in gateway.upstream_requests] == [True, True]
    assert (gateway.only_record().stream, gateway.only_record().usage.total_tokens) == (False, 312)


def test_an_upstream_that_answers_a_streamed_request_in_one_piece_is_read_all_the_same():
    whole = httpx.Response(
        200,
        json={"id": "c1", "model": "qwen-upstream", "choices": [{"message": {"content": "pong"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}},
    )
    gateway = _gateway(Model(whole), Searches())

    message = gateway.call("POST", MESSAGES, headers=AUTH, json=_ASK).json()

    assert (message["content"], message["stop_reason"], message["usage"]["input_tokens"]) == ([{"type": "text", "text": "pong"}], "end_turn", 3)
    assert gateway.only_record().usage.total_tokens == 5


def test_a_model_that_answers_without_searching_is_passed_on_as_it_streams():
    gateway = _gateway(Model(_saying("pong", _usage(40, 2))), Searches())

    events = _events(gateway.call("POST", MESSAGES, headers=AUTH, json={**_ASK, "stream": True}))

    assert _blocks(events) == [{"type": "text", "text": "pong"}]
    assert events[-2]["usage"]["server_tool_use"] == {"web_search_requests": 0} and len(gateway.upstream_requests) == 1
    assert gateway.only_record().usage.details is None


def test_without_a_search_service_the_model_is_told_so_instead_of_being_left_to_invent_results():
    searches = Searches()
    gateway = _gateway(Model(_calling(("web_search", {"query": "gateway conformance"})), _saying("I could not search.")), searches, configured=False)

    events = _events(gateway.call("POST", MESSAGES, headers=AUTH, json={**_ASK, "stream": True}))

    used, result, text = _blocks(events)
    assert result == {"type": "web_search_tool_result", "tool_use_id": used["id"], "content": {"type": "web_search_tool_result_error", "error_code": "unavailable"}}
    assert text["text"] == "I could not search." and searches.asked == []
    told = json.loads(gateway.upstream_requests[1].content)["messages"][-1]
    assert told["role"] == "tool" and "Do not guess what it would have found" in told["content"]
    assert events[-2]["usage"]["server_tool_use"] == {"web_search_requests": 0}


@pytest.mark.parametrize(("failing", "code"), [("unavailable", "unavailable"), ("too_many_requests", "too_many_requests")])
def test_a_search_that_fails_is_reported_in_anthropics_error_block_and_the_turn_goes_on(failing, code):
    gateway = _gateway(Model(_calling(("web_search", {"query": "x"})), _saying("No luck.")), Searches(failing=failing))

    blocks = _blocks(_events(gateway.call("POST", MESSAGES, headers=AUTH, json={**_ASK, "stream": True})))

    assert blocks[1]["content"] == {"type": "web_search_tool_result_error", "error_code": code} and blocks[2]["text"] == "No luck."


def test_a_turn_runs_no_more_searches_than_its_tool_allows_and_never_the_same_one_twice():
    searches = Searches()
    model = Model(
        _calling(("web_search", {"query": "one"}), ("web_search", {"query": "one"}), ("web_search", {"query": "two"}), ("web_search", {"query": ""})),
        _saying("Done."),
    )
    gateway = _gateway(model, searches)

    events = _events(gateway.call("POST", MESSAGES, headers=AUTH, json={**_ASK, "tools": [{**_SEARCH_TOOL, "max_uses": 1}], "stream": True}))

    results = [block["content"] for block in _blocks(events) if block["type"] == "web_search_tool_result"]
    # The repeated query gets the answer it already had; the second query is one too many; an empty one is no query.
    assert [content if isinstance(content, dict) else "results" for content in results] == [
        "results",
        "results",
        {"type": "web_search_tool_result_error", "error_code": "max_uses_exceeded"},
        {"type": "web_search_tool_result_error", "error_code": "invalid_tool_input"},
    ]
    assert [query for _settings, query, _tool in searches.asked] == ["one"]
    assert events[-2]["usage"]["server_tool_use"] == {"web_search_requests": 1}


def test_a_model_that_never_stops_searching_is_asked_a_bounded_number_of_times():
    searches = Searches()
    # One search allowed: the first answer, one for that search's results, one to answer in. It searches every time.
    turns = [_calling(("web_search", {"query": f"attempt {number}"})) for number in range(6)]
    gateway = _gateway(Model(*turns), searches)

    events = _events(gateway.call("POST", MESSAGES, headers=AUTH, json={**_ASK, "tools": [{**_SEARCH_TOOL, "max_uses": 1}], "stream": True}))

    assert len(gateway.upstream_requests) == 3 and [query for _settings, query, _tool in searches.asked] == ["attempt 0"]
    results = [block["content"] for block in _blocks(events) if block["type"] == "web_search_tool_result"]
    assert [content["error_code"] for content in results[1:]] == ["max_uses_exceeded", "max_uses_exceeded"]
    # The turn still ends as a message ends, and everything asked upstream is in its usage.
    assert [event["type"] for event in events][-2:] == ["message_delta", "message_stop"]
    assert (events[-2]["delta"]["stop_reason"], events[-2]["usage"]["output_tokens"]) == ("end_turn", 36)
    assert gateway.only_record().status_code == 200


def test_the_callers_domain_lists_hold_whatever_the_search_service_returned():
    searches = Searches()
    gateway = _gateway(Model(_calling(("web_search", {"query": "x"})), _saying("ok")), searches)
    tool = {**_SEARCH_TOOL, "blocked_domains": ["example.com"]}

    blocks = _blocks(_events(gateway.call("POST", MESSAGES, headers=AUTH, json={**_ASK, "tools": [tool], "stream": True})))

    # blog.example.com is under the blocked example.com.
    assert [item["url"] for item in blocks[1]["content"]] == ["https://example.org/suite"]
    assert searches.asked[0][2].blocked_domains == ("example.com",)


def test_a_turn_that_also_calls_the_callers_tools_is_handed_back_with_the_search_already_answered():
    read = {"name": "Read", "description": "read a file", "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}}}
    gateway = _gateway(Model(_calling(("web_search", {"query": "x"}), ("Read", {"file_path": "notes.txt"}), said="Checking both.")), Searches())

    events = _events(gateway.call("POST", MESSAGES, headers=AUTH, json={**_ASK, "tools": [read, _SEARCH_TOOL], "stream": True}))

    assert [block["type"] for block in _blocks(events)] == ["text", "server_tool_use", "tool_use", "web_search_tool_result"]
    # The caller runs its tool and comes back; nothing more is asked of the model in this turn.
    assert events[-2]["delta"]["stop_reason"] == "tool_use" and len(gateway.upstream_requests) == 1


def test_a_forced_search_is_not_forced_again_once_it_was_made():
    gateway = _gateway(Model(_calling(("web_search", {"query": "x"})), _saying("ok")), Searches())

    gateway.call("POST", MESSAGES, headers=AUTH, json={**_ASK, "tool_choice": {"type": "tool", "name": "web_search"}, "stream": True})

    first, second = (json.loads(request.content) for request in gateway.upstream_requests)
    assert first["tool_choice"] == {"type": "function", "function": {"name": "web_search"}} and second["tool_choice"] == "auto"


def test_a_later_answer_that_fails_ends_the_stream_with_an_error_and_is_logged_as_one():
    gateway = _gateway(Model(_calling(("web_search", {"query": "x"})), httpx.Response(500, json={"error": {"message": "boom"}})), Searches())

    events = _events(gateway.call("POST", MESSAGES, headers=AUTH, json={**_ASK, "stream": True}))

    assert [event["type"] for event in events][-1] == "error"
    assert events[-1]["error"] == {"type": "api_error", "message": "The model service failed with status 500."}
    record = gateway.only_record()
    assert (record.status_code, record.error_type, record.error_code) == (200, "upstream_error", "upstream_stream_error")
    # What the first answer used is still counted.
    assert record.usage.total_tokens == 112


def test_a_later_answer_that_fails_is_a_502_for_a_caller_that_does_not_stream():
    gateway = _gateway(Model(_calling(("web_search", {"query": "x"})), httpx.Response(500, json={"error": {"message": "boom"}})), Searches())

    response = gateway.call("POST", MESSAGES, headers=AUTH, json=_ASK)

    assert (response.status_code, response.json()["error"]["type"]) == (502, "api_error")
    assert (gateway.only_record().status_code, gateway.only_record().usage.total_tokens) == (502, 112)


def test_a_first_answer_that_refuses_is_relayed_like_any_refusal():
    gateway = _gateway(Model(httpx.Response(400, json={"error": {"message": "max_tokens is too large", "type": "invalid_request_error"}})), Searches())

    response = gateway.call("POST", MESSAGES, headers=AUTH, json={**_ASK, "stream": True})

    assert (response.status_code, response.json()["error"]["message"]) == (400, "max_tokens is too large")
    assert gateway.only_record().status_code == 400


# --- upstreams that speak Messages themselves -------------------------------------------------------------------------


def _event(kind: str, **fields: Any) -> bytes:
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **fields})}\n\n".encode()


def _native_calling(query: str) -> list[bytes]:
    return [
        _event("message_start", message={"id": "msg_up_1", "type": "message", "role": "assistant", "model": "qwen-upstream", "content": [], "usage": {"input_tokens": 60, "output_tokens": 0}}),
        _event("content_block_start", index=0, content_block={"type": "thinking", "thinking": "", "signature": ""}),
        _event("content_block_delta", index=0, delta={"type": "thinking_delta", "thinking": "I should search."}),
        _event("content_block_stop", index=0),
        _event("content_block_start", index=1, content_block={"type": "tool_use", "id": "toolu_up_1", "name": "web_search", "input": {}}),
        _event("content_block_delta", index=1, delta={"type": "input_json_delta", "partial_json": json.dumps({"query": query})}),
        _event("content_block_stop", index=1),
        _event("message_delta", delta={"stop_reason": "tool_use", "stop_sequence": None}, usage={"output_tokens": 25}),
        _event("message_stop"),
    ]


def _native_saying(text: str) -> list[bytes]:
    return [
        _event(
            "message_start",
            message={
                "id": "msg_up_2",
                "type": "message",
                "role": "assistant",
                "model": "qwen-upstream",
                "content": [],
                "usage": {"input_tokens": 140, "cache_read_input_tokens": 50, "output_tokens": 0},
            },
        ),
        _event("content_block_start", index=0, content_block={"type": "text", "text": ""}),
        _event("content_block_delta", index=0, delta={"type": "text_delta", "text": text}),
        _event("content_block_stop", index=0),
        _event("message_delta", delta={"stop_reason": "end_turn", "stop_sequence": None}, usage={"output_tokens": 9}),
        _event("message_stop"),
    ]


def test_a_service_with_a_messages_api_of_its_own_is_asked_there_and_does_not_get_the_server_tool_either():
    # DashScope's Messages API takes the request and drops Anthropic's server tool without a word.
    model = Model(_native_calling("gateway conformance"), _native_saying("A suite exists."))
    gateway = _gateway(model, Searches())
    target = UpstreamTarget(CHAT_ID, "Tongyi-Qianwen", "qwen-upstream", "http://upstream.test/compatible-mode/v1", "upstream-key", messages_root="http://upstream.test/apps/anthropic")
    gateway.store.models["chat-default"] = ResolvedModel(CHAT_ID, "chat-default", "chat", target)

    events = _events(gateway.call("POST", MESSAGES, headers={**AUTH, "anthropic-version": "2023-06-01"}, json={**_ASK, "stream": True}))

    assert [request.url.path for request in gateway.upstream_requests] == ["/apps/anthropic/v1/messages"] * 2
    first, second = (json.loads(request.content) for request in gateway.upstream_requests)
    assert first["tools"][0]["name"] == "web_search" and "input_schema" in first["tools"][0] and "type" not in first["tools"][0]
    # The model's own blocks go back as it sent them, thinking included, with the search's result after them.
    assert [block["type"] for block in second["messages"][-2]["content"]] == ["thinking", "tool_use"]
    assert second["messages"][-1]["content"][0]["tool_use_id"] == "toolu_up_1"
    assert [block["type"] for block in _blocks(events)] == ["thinking", "server_tool_use", "web_search_tool_result", "text"]
    assert events[-2]["usage"] == {"input_tokens": 200, "output_tokens": 34, "cache_read_input_tokens": 50, "cache_creation_input_tokens": 0, "server_tool_use": {"web_search_requests": 1}}
    assert gateway.only_record().usage.total_tokens == 284


def test_anthropic_runs_its_own_web_search_so_its_requests_are_left_alone():
    answered = Model(_native_saying("Searched by Anthropic."))
    gateway = _gateway(answered, Searches())
    gateway.store.models["chat-default"] = ResolvedModel(
        CHAT_ID, "chat-default", "chat", UpstreamTarget(CHAT_ID, "Anthropic", "claude-upstream", "https://anthropic.test", "upstream-key", dialect=ANTHROPIC)
    )

    response = gateway.call("POST", MESSAGES, headers={**AUTH, "anthropic-version": "2023-06-01"}, json={**_ASK, "stream": True})

    assert response.status_code == 200 and json.loads(gateway.upstream_requests[0].content)["tools"] == [_SEARCH_TOOL]
    assert "server_tool_use" not in _events(response)[-2]["usage"]


# --- the search itself ------------------------------------------------------------------------------------------------


class _Result:
    def __init__(self, **fields: Any) -> None:
        self.__dict__.update(fields)


class _SearchApi:
    """Stands in for LiteLLM, whose own HTTP client the tests cannot script."""

    suppress_debug_info = False

    def __init__(self, answer: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self._answer = answer

    async def asearch(self, **options: Any) -> Any:
        self.calls.append(options)
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer


async def test_a_search_goes_to_the_owners_service_with_the_callers_limits(monkeypatch):
    results = [
        _Result(title="Conformance suite", url="https://example.org/suite", snippet="s" * 5000, date="2026-11-30"),
        _Result(title="No address", url=None, snippet="dropped"),
        _Result(title="Second", url="https://example.org/2", snippet="", date=None, last_updated="2026-11-01"),
        _Result(title="Third", url="https://example.org/3", snippet="x"),
    ]
    api = _SearchApi(_Result(results=results))
    monkeypatch.setattr(web_search, "_litellm", api)
    settings = SearchSettings(provider="searxng", api_base="http://searx.internal:8080", max_results=2)

    hits = await web_search.search(settings, "gateway conformance", SearchTool(name="web_search", allowed_domains=("example.org",), country="DE"))

    assert api.calls == [
        {
            "query": "gateway conformance",
            "search_provider": "searxng",
            "max_results": 2,
            "timeout": 20.0,
            "api_base": "http://searx.internal:8080",
            "search_domain_filter": ["example.org"],
            "country": "DE",
        }
    ]
    assert [(hit.title, hit.url, hit.date) for hit in hits] == [("Conformance suite", "https://example.org/suite", "2026-11-30"), ("Second", "https://example.org/2", "2026-11-01")]
    assert len(hits[0].snippet) == 2000


class _Refused(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


@pytest.mark.parametrize(
    ("error", "code"),
    [(_Refused(429, "slow down"), "too_many_requests"), (_Refused(401, "bad key tvly-secret in https://api.test/?key=tvly-secret"), "unavailable"), (TimeoutError(), "unavailable")],
)
async def test_whatever_the_search_service_does_the_turn_is_told_one_of_anthropics_codes(monkeypatch, error, code):
    monkeypatch.setattr(web_search, "_litellm", _SearchApi(error))

    with pytest.raises(SearchFailed) as failed:
        await web_search.search(_TAVILY, "x", SearchTool(name="web_search"))

    assert failed.value.code == code
    # What the owner trying the service out is shown says what happened, without the key.
    assert type(error).__name__ in failed.value.detail and "tvly-secret" not in failed.value.detail


def test_every_service_offered_is_one_litellm_can_search_with_and_the_api_takes_the_same_names():
    from litellm.types.utils import SearchProviders

    assert set(web_search.PROVIDERS) <= {provider.value for provider in SearchProviders}
    assert set(get_args(SearchProvider)) == set(web_search.PROVIDERS)


def test_stored_settings_that_name_no_known_service_mean_none_is_set_up():
    assert web_search.settings_of(None) is None and web_search.settings_of({"provider": "bing"}) is None
    assert web_search.settings_of({"provider": "tavily", "api_key": "k", "max_results": 99}) == SearchSettings(provider="tavily", api_key="k", max_results=5)


def test_the_settings_body_tells_leaving_web_search_out_from_switching_it_off():
    assert "web_search" not in GatewaySettingsPatch().model_fields_set
    assert GatewaySettingsPatch(web_search=None).model_fields_set == {"web_search"}
    assert WebSearchSettings(provider="searxng", api_base=" http://searx.internal:8080 ").api_base == "http://searx.internal:8080"
    with pytest.raises(ValueError):
        WebSearchSettings(provider="searxng", api_base="searx.internal")
    with pytest.raises(ValueError):
        WebSearchSettings(provider="bing")
