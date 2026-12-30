"""A model's tool batch starts as a whole or not at all, decoded by the real SDKs."""

import json
from collections.abc import AsyncIterator, Callable
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from agent.journal import ToolTarget
from agent.model_turns import AgentTurns
from core.llm import chat
from tests.support.openai_http import finish_test_logging, intercept_chat
from tests.support.run_progress import Memory

TOOLS = [{"type": "function", "function": {"name": name, "parameters": {"type": "object", "properties": {}}}} for name in ("send", "other", "search_knowledge")]
GOOD = '{"to":"good"}'


class Session:
    """The only door to a tool. A refused batch must never open it."""

    def __init__(self) -> None:
        self.started: list[tuple[str, dict[str, Any]]] = []

    async def tool_call_async(self, name: str, args: dict[str, Any]) -> str:
        self.started.append((name, args))
        return "applied"


@pytest.fixture(params=[False, True], ids=["plain", "recorded"])
def recorded(request: pytest.FixtureRequest) -> bool:
    """Whether every turn is saved. The loop must not behave differently, and a refused batch must leave no record."""
    return bool(request.param)


@pytest.fixture(params=["base", "litellm", "litellm-deepseek"])
async def model(request: pytest.FixtureRequest, recorded: bool) -> AsyncIterator[Any]:
    options = {"max_retries": 1, "max_rounds": 2, "retry_interval": 0}
    if request.param == "base":
        client: Any = chat.Base("controlled", "test-model", "https://controlled.invalid/v1", **options)
        client.recorded = recorded
        try:
            yield client
        finally:
            client.client.close()
            await client.async_client.close()
    else:
        provider, name = ("DeepSeek", "deepseek-chat") if request.param.endswith("deepseek") else ("OpenAI", "test-model")
        client = chat.LiteLLMBase("controlled", name, "https://controlled.invalid/v1", provider=provider, **options)
        client.recorded = recorded
        try:
            yield client
        finally:
            await finish_test_logging()


def call(index: int, raw: str = GOOD, *, call_id: str | None = None, name: str = "send") -> dict[str, Any]:
    return {"index": index, "id": call_id or f"id-{index}", "type": "function", "function": {"name": name, "arguments": raw}}


def _envelope(kind: str, choices: list[dict[str, Any]]) -> dict[str, Any]:
    return {"id": "controlled", "object": kind, "created": 1, "model": "test-model", "choices": choices}


def sse(request: httpx.Request, deltas: list[list[dict[str, Any]]], finish: str = "tool_calls", *, choices: tuple[int, ...] = ()) -> httpx.Response:
    chunks = [
        _envelope("chat.completion.chunk", [{"index": choices[i] if choices else 0, "delta": {"role": "assistant", "content": None, "tool_calls": calls}, "finish_reason": None}])
        for i, calls in enumerate(deltas)
    ]
    chunks.append(_envelope("chat.completion.chunk", [{"index": 0, "delta": {}, "finish_reason": finish}]))
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
    return httpx.Response(200, content=body + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"}, request=request)


def reply(request: httpx.Request, calls: list[dict[str, Any]], *, stream: bool, finish: str = "tool_calls") -> httpx.Response:
    if stream:
        return sse(request, [calls], finish)
    calls = [{key: value for key, value in item.items() if key != "index"} for item in calls]
    message = {"role": "assistant", "content": None, "tool_calls": calls}
    return httpx.Response(200, json=_envelope("chat.completion", [{"index": 0, "message": message, "finish_reason": finish}]), request=request)


def finished(request: httpx.Request, *, stream: bool) -> httpx.Response:
    message = {"role": "assistant", "content": "finished"}
    choice = {"index": 0, "delta" if stream else "message": message, "finish_reason": "stop"}
    if stream:
        body = f"data: {json.dumps(_envelope('chat.completion.chunk', [choice]))}\n\ndata: [DONE]\n\n"
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"}, request=request)
    return httpx.Response(200, json=_envelope("chat.completion", [choice]), request=request)


class Exchange:
    def __init__(self, patch: pytest.MonkeyPatch, model: Any, stream: bool, first: Callable[[httpx.Request], httpx.Response]) -> None:
        self.model, self.stream = model, stream
        self.session = Session()
        self.requests: list[list[dict[str, Any]]] = []
        self.turns = [first]
        self.memory = Memory()
        targets = {tool["function"]["name"]: ToolTarget("mcp-a", tool["function"]["name"], None) for tool in TOOLS}
        self.options = {"turns": AgentTurns(self.memory.progress(), "node", targets)} if model.recorded else {}
        model.bind_tools(self.session, TOOLS)

        def respond(request: httpx.Request) -> httpx.Response:
            self.requests.append(json.loads(request.content)["messages"])
            step = len(self.requests) - 1
            return self.turns[step](request) if step < len(self.turns) else finished(request, stream=stream)

        intercept_chat(patch, respond)

    async def run(self) -> str:
        history = [{"role": "user", "content": "question"}]
        if self.stream:
            return "".join([item async for item in self.model.async_chat_streamly_with_tools("", history, {}, **self.options) if isinstance(item, str)])
        answer: str = (await self.model.async_chat_with_tools("", history, {}, **self.options))[0]
        return answer

    async def refused(self) -> None:
        answer = await self.run()
        assert "**ERROR**" in answer and "finished" not in answer
        assert self.session.started == [] and self.memory.log == []
        # The refusal is final. The same generation is not requested again.
        assert len(self.requests) == 1


_CHANGES: dict[str, dict[str, Any]] = {
    "id": {"id": "id-other"},
    "name": {"function": {"name": "other", "arguments": '"bad"}'}},
    "id-and-name": {"id": "id-other", "function": {"name": "other", "arguments": '"bad"}'}},
}


@pytest.mark.parametrize("sibling", ["before", "after"])
@pytest.mark.parametrize("change", _CHANGES)
async def test_slot_that_changes_identity_starts_nothing(monkeypatch: pytest.MonkeyPatch, model: Any, change: str, sibling: str) -> None:
    good, slot = (0, 1) if sibling == "before" else (1, 0)
    opening = [call(slot, '{"to":'), call(good)]
    if sibling == "before":
        opening.reverse()
    fragment = {"index": slot, "function": {"arguments": '"bad"}'}} | _CHANGES[change]
    await Exchange(monkeypatch, model, True, lambda request: sse(request, [opening, [fragment]])).refused()


@pytest.mark.parametrize(
    "deltas",
    [
        [[call(0), call(1, call_id="id-0")]],
        [[call(0)], [call(1, call_id="id-0", name="other")]],
        [[{k: v for k, v in call(0).items() if k != "id"}, call(1)]],
        [[call(0), call(1, name="not_bound")]],
        [[call(0), call(-1)]],
    ],
    ids=["same-id-two-slots", "same-id-later-slot", "no-id", "unbound-sibling", "negative-index"],
)
async def test_contradictory_slots_start_nothing(monkeypatch: pytest.MonkeyPatch, model: Any, deltas: list[list[dict[str, Any]]]) -> None:
    await Exchange(monkeypatch, model, True, lambda request: sse(request, deltas)).refused()


async def test_calls_without_an_index_are_never_joined(monkeypatch: pytest.MonkeyPatch, model: Any) -> None:
    calls = [{key: value for key, value in call(i, json.dumps({"to": i})).items() if key != "index"} for i in range(2)]
    exchange = Exchange(monkeypatch, model, True, lambda request: sse(request, [calls]))
    if isinstance(model, chat.LiteLLMBase):
        # LiteLLM numbers them by position, so both calls stay whole.
        assert "finished" in await exchange.run()
        assert exchange.session.started == [("send", {"to": 0}), ("send", {"to": 1})]
    else:
        await exchange.refused()


async def test_slot_that_changes_type(monkeypatch: pytest.MonkeyPatch, model: Any) -> None:
    deltas = [[call(0)], [{"index": 0, "type": "custom", "function": {"arguments": ""}}]]
    exchange = Exchange(monkeypatch, model, True, lambda request: sse(request, deltas))
    if isinstance(model, chat.LiteLLMBase) and model.provider == "OpenAI":
        # LiteLLM logs a fragment it cannot decode and hands us an empty one. We
        # cannot see the conflict, so this pairing stays closed to guarded runs.
        assert "finished" in await exchange.run()
        assert exchange.session.started == [("send", {"to": "good"})]
    else:
        await exchange.refused()


async def test_fragments_of_two_choices_are_not_joined(monkeypatch: pytest.MonkeyPatch, model: Any) -> None:
    deltas = [[call(0, '{"to":')], [{"index": 0, "function": {"arguments": '"bad"}'}}]]
    await Exchange(monkeypatch, model, True, lambda request: sse(request, deltas, choices=(0, 1))).refused()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("position", [0, 1])
@pytest.mark.parametrize(
    "raw",
    ['{"to":"a","to":"b"}', '{"to":"a","to":"a"}', '{"o":[{"to":"a","to":"b"}]}', '{"to":"a","\\u0074o":"b"}'],
    ids=["top", "equal-values", "nested", "escaped"],
)
async def test_repeated_field_starts_nothing(monkeypatch: pytest.MonkeyPatch, model: Any, stream: bool, position: int, raw: str) -> None:
    calls = [call(i, raw if i == position else GOOD) for i in range(2)]
    await Exchange(monkeypatch, model, stream, lambda request: reply(request, calls, stream=stream)).refused()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("position", [0, 1])
@pytest.mark.parametrize("raw", ['{"to":', '{"n":NaN}', '{"n":-Infinity}', '{"n":1e999}', '{"to":"a"}{"to":"b"}', "{'to':'a'}"])
async def test_undecodable_arguments_start_nothing(monkeypatch: pytest.MonkeyPatch, model: Any, stream: bool, position: int, raw: str) -> None:
    calls = [call(i, raw if i == position else GOOD) for i in range(2)]
    await Exchange(monkeypatch, model, stream, lambda request: reply(request, calls, stream=stream)).refused()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("finish", ["length", "content_filter"])
async def test_cut_short_batch_starts_nothing(monkeypatch: pytest.MonkeyPatch, model: Any, stream: bool, finish: str) -> None:
    await Exchange(monkeypatch, model, stream, lambda request: reply(request, [call(0), call(1)], stream=stream, finish=finish)).refused()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("position", [0, 1])
@pytest.mark.parametrize("raw", ["[]", "null", '"text"', "7"])
async def test_non_object_holds_its_siblings_until_the_model_corrects_it(monkeypatch: pytest.MonkeyPatch, model: Any, stream: bool, position: int, raw: str) -> None:
    calls = [call(i, raw if i == position else GOOD) for i in range(2)]
    exchange = Exchange(monkeypatch, model, stream, lambda request: reply(request, calls, stream=stream))
    before: list[int] = []

    def corrected(request: httpx.Request) -> httpx.Response:
        before.append(len(exchange.session.started))
        return reply(request, [call(0, '{"to":"a"}', call_id="new-0"), call(1, call_id="new-1")], stream=stream)

    exchange.turns.append(corrected)
    answer = await exchange.run()
    assert before == [0]
    assert sorted(args["to"] for _, args in exchange.session.started) == ["a", "good"]
    assert "finished" in answer and len(exchange.requests) == 3
    results = {item["tool_call_id"]: item["content"] for item in exchange.requests[1] if item["role"] == "tool"}
    assert "must be a JSON object" in results[f"id-{position}"]
    assert results[f"id-{1 - position}"].startswith("Not executed")


async def test_legitimate_fragments_keep_every_call(monkeypatch: pytest.MonkeyPatch, model: Any) -> None:
    deltas = [
        [call(0, '{"n":'), call(1, '{"to":"x')],
        # Interleaved, with the identity omitted, blank or repeated unchanged.
        [{"index": 1, "function": {"arguments": "x"}}],
        [{"index": 0, "id": "", "function": {"name": "", "arguments": "0"}}],
        [{"index": 1, "id": "id-1", "type": "function", "function": {"name": "send", "arguments": 'x"}'}}],
        [{"index": 0, "function": {"arguments": ',"on":false,"text":"","o":{"n":0}}'}}],
    ]
    exchange = Exchange(monkeypatch, model, True, lambda request: sse(request, deltas))
    assert "finished" in await exchange.run()
    assert exchange.session.started == [("send", {"n": 0, "on": False, "text": "", "o": {"n": 0}}), ("send", {"to": "xxx"})]
    calls = exchange.requests[1][1]["tool_calls"]
    assert [(item["id"], item["function"]["name"]) for item in calls] == [("id-0", "send"), ("id-1", "send")]


@pytest.mark.parametrize("stream", [False, True])
async def test_equal_field_names_in_different_objects_and_equal_calls_are_fine(monkeypatch: pytest.MonkeyPatch, model: Any, stream: bool) -> None:
    raw = '{"to":"a","o":{"to":"a"},"l":[{"to":1},{"to":1}]}'
    exchange = Exchange(monkeypatch, model, stream, lambda request: reply(request, [call(0, raw), call(1, raw)], stream=stream))
    assert "finished" in await exchange.run()
    assert [args for _, args in exchange.session.started] == [json.loads(raw)] * 2


@pytest.mark.parametrize("stream", [False, True])
async def test_call_id_is_unique_within_one_generation_only(monkeypatch: pytest.MonkeyPatch, model: Any, stream: bool) -> None:
    def ask(request: httpx.Request) -> httpx.Response:
        return reply(request, [call(0)], stream=stream)

    for _ in range(2):
        assert "finished" in await Exchange(monkeypatch, model, stream, ask).run()
    # The same generation that repeats an ID has lost track of what it asked for.
    exchange = Exchange(monkeypatch, model, stream, ask)
    exchange.turns.append(ask)
    assert "**ERROR**" in await exchange.run()
    assert len(exchange.session.started) == 1


@pytest.mark.parametrize("fragmented", [False, True])
async def test_streamed_tools_follow_index_not_arrival(monkeypatch: pytest.MonkeyPatch, model: Any, fragmented: bool) -> None:
    first = call(1, '{"query":', name="search_" if fragmented else "search_knowledge", call_id="call-" if fragmented else "call-1")
    finish = call(1, '"book"}', name="knowledge" if fragmented else "search_knowledge", call_id="1" if fragmented else "call-1")
    deltas = [[first], [call(0, '{"to":')], [finish, {"index": 0, "function": {"arguments": '"good"}'}}]]
    exchange = Exchange(monkeypatch, model, True, lambda request: sse(request, deltas))
    assert "finished" in await exchange.run()
    assert exchange.session.started == [("send", {"to": "good"}), ("search_knowledge", {"query": "book"})]
    assert len(exchange.requests) == 2
    messages = exchange.requests[1]
    assert [(item["id"], item["function"]["name"]) for item in messages[1]["tool_calls"]] == [("id-0", "send"), ("call-1", "search_knowledge")]
    assert [msg["tool_call_id"] for msg in messages if msg["role"] == "tool"] == ["id-0", "call-1"]


async def test_missing_first_tool_slot_starts_nothing(monkeypatch: pytest.MonkeyPatch, model: Any) -> None:
    await Exchange(monkeypatch, model, True, lambda request: sse(request, [[call(1)]])).refused()


@pytest.mark.parametrize("prefix", ["s", "search_", "search_knowledg"])
async def test_incomplete_tool_name_holds_every_sibling(monkeypatch: pytest.MonkeyPatch, model: Any, prefix: str) -> None:
    deltas = [[call(1, name=prefix)], [call(0)]]
    await Exchange(monkeypatch, model, True, lambda request: sse(request, deltas)).refused()


async def test_text_before_fragmented_call_is_live_and_tool_runs_once(monkeypatch: pytest.MonkeyPatch, model: Any) -> None:
    def response(request: httpx.Request) -> httpx.Response:
        chunks = [
            _envelope("chat.completion.chunk", [{"index": 0, "delta": delta, "finish_reason": None}])
            for delta in ({"role": "assistant", "reasoning_content": "consider"}, {"content": "part"}, {"content": "part"})
        ]
        prefix = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks).encode()
        tail = sse(request, [[call(0, '{"to":')], [{"index": 0, "function": {"arguments": '"good"}'}}]])
        return httpx.Response(200, content=prefix + tail.content, headers={"content-type": "text/event-stream"}, request=request)

    from api.db.services.llm_service import LLMBundle

    exchange = Exchange(monkeypatch, model, True, response)
    # The SDK stream includes private tool records for the run journal. Only the
    # non-verbose bundle defines the public delta contract consumed by Agent.
    bundle = LLMBundle.__new__(LLMBundle)
    bundle.mdl, bundle.is_tools, bundle.langfuse, bundle.verbose_tool_use = model, True, None, False
    bundle._record_usage_async = AsyncMock(return_value=True)
    history = [{"role": "user", "content": "question"}]
    answer = "".join([delta async for delta in bundle.async_chat_streamly_delta("", history, {}, **exchange.options)])
    assert answer.count("partpart") == 1 and answer.count("finished") == 1
    assert exchange.session.started == [("send", {"to": "good"})]
    assert len(exchange.requests) == 2
    first, result = exchange.requests[1][-2:]
    assert len(first["tool_calls"]) == 1 and first["tool_calls"][0]["id"] == "id-0"
    assert result["role"] == "tool" and result["tool_call_id"] == "id-0" and result["content"] == "applied"
    assert "applied" not in answer and GOOD not in answer
