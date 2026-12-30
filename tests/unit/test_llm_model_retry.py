"""The model request may repeat. Its tool batch and emitted output may not."""

import asyncio
import json
from collections.abc import AsyncIterator
from copy import deepcopy
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from agent.component.llm import LLM, LLMParam
from agent.tools.base import LLMToolPluginCallSession, ToolBase
from api.db.services.llm_service import LLMBundle
from common.exceptions import TOOL_FAILED, TaskCanceledException, ToolError
from common.mcp_interactions import MCPInteractionPaused
from common.mcp_tool_call_conn import MCPToolCallSession, MCPToolTimeoutError
from common.token_utils import ChatTokens
from core.llm import chat
from tests.support.openai_http import finish_test_logging, intercept_chat

TOOLS = [{"type": "function", "function": {"name": name, "parameters": {"type": "object", "properties": {}}}} for name in ("send", "other")]


class Session:
    def __init__(self, error: BaseException | None = None) -> None:
        self.calls: list[str] = []
        self.error = error

    async def tool_call_async(self, name: str, args: dict[str, Any]) -> str:
        self.calls.append(name)
        if name == "other" and self.error:
            raise self.error
        return "applied"


@pytest.fixture(params=["base", "litellm"])
async def model(request: pytest.FixtureRequest) -> AsyncIterator[Any]:
    options = {"max_retries": 1, "max_rounds": 1, "retry_interval": 0}
    if request.param == "base":
        client = chat.Base("controlled", "test-model", "https://controlled.invalid/v1", **options)
        try:
            yield client
        finally:
            client.client.close()
            await client.async_client.close()
    else:
        try:
            yield chat.LiteLLMBase("controlled", "test-model", "https://controlled.invalid/v1", provider="OpenAI", **options)
        finally:
            await finish_test_logging()


async def run(model: Any, stream: bool, *, tools: bool = True) -> tuple[str, ChatTokens]:
    history = [{"role": "user", "content": "question"}]
    if stream:
        method = model.async_chat_streamly_with_tools if tools else model.async_chat_streamly
        *parts, tokens = [item async for item in method("", history, {})]
        return "".join(parts), tokens
    method = model.async_chat_with_tools if tools else model.async_chat
    return await method("", history, {})


def response(request: httpx.Request, *, stream: bool, names: tuple[str, ...] = ()) -> httpx.Response:
    message: dict[str, Any] = {"role": "assistant", "content": None if names else "finished"}
    if names:
        calls = [{"id": f"id-{name}", "type": "function", "function": {"name": name, "arguments": "{}"}} for name in names]
        message["tool_calls"] = [{**tc, "index": i} for i, tc in enumerate(calls)] if stream else calls
    envelope = {
        "id": "controlled",
        "object": "chat.completion.chunk" if stream else "chat.completion",
        "created": 1,
        "model": "test-model",
        "choices": [{"index": 0, "delta" if stream else "message": message, "finish_reason": "tool_calls" if names else "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    }
    if stream:
        return httpx.Response(200, content=f"data: {json.dumps(envelope)}\n\ndata: [DONE]\n\n", headers={"content-type": "text/event-stream"}, request=request)
    return httpx.Response(200, json=envelope, request=request)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("parallel", [False, True])
async def test_retry_continues_after_tools_without_restarting(monkeypatch: pytest.MonkeyPatch, model: Any, stream: bool, parallel: bool) -> None:
    requests: list[list[dict[str, Any]]] = []
    names = ("send", "other") if parallel else ("send",)
    session = Session(TimeoutError("503 uncertain external result"))
    model.bind_tools(session, TOOLS)

    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content)["messages"]
        requests.append(messages)
        if len(requests) == 2:
            # Expose the failure to the model retry boundary even on an SDK with hidden retries.
            return httpx.Response(503, json={"error": {"message": "503 service unavailable"}}, headers={"x-should-retry": "false"}, request=request)
        return response(request, stream=stream, names=names if len(messages) == 1 else ())

    intercept_chat(monkeypatch, respond)
    answer, tokens = await run(model, stream)
    assert session.calls == list(names) and len(requests) == 3
    assert requests[1] == requests[2]
    replies = requests[-1][2:]
    assert [item["tool_call_id"] for item in replies] == [f"id-{name}" for name in names]
    assert [item["content"] for item in replies] == (["applied", TOOL_FAILED] if parallel else ["applied"])
    assert "uncertain" not in answer and answer.count("applied") == 1 and answer.endswith("finished")
    assert (tokens.calls, tokens.prompt, tokens.completion, int(tokens)) == (2, 6, 4, 10)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("retries", [0, 1])
async def test_sdk_never_multiplies_budget(monkeypatch: pytest.MonkeyPatch, model: Any, stream: bool, retries: int) -> None:
    model.max_retries = retries
    attempts: list[str | None] = []

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(request.headers.get("x-stainless-retry-count"))
        return httpx.Response(503, json={"error": {"message": "503 service unavailable"}}, headers={"retry-after-ms": "1"}, request=request)

    intercept_chat(monkeypatch, respond)
    answer, _ = await run(model, stream, tools=False)
    assert answer.startswith("**ERROR**")
    assert len(attempts) == retries + 1 and set(attempts) <= {"0", None}


def turn(content: str = "", *, calls: tuple[str, ...] = (), call_id: str = "a", thought: str = "") -> Any:
    tools = [SimpleNamespace(index=i, id=f"{call_id}-{name}", function=SimpleNamespace(name=name, arguments="{}")) for i, name in enumerate(calls)]
    msg = SimpleNamespace(content=content, tool_calls=tools, reasoning_content=thought)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, delta=msg, finish_reason="stop")], usage={"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7})


class Stream:
    def __init__(self, *items: Any) -> None:
        self.items = items
        self.closed = False

    async def __aenter__(self) -> "Stream":
        return self

    async def __aexit__(self, *args: Any) -> None:
        self.closed = True

    async def __aiter__(self) -> AsyncIterator[Any]:
        for item in self.items:
            if isinstance(item, BaseException):
                raise item
            yield item


def scripted(monkeypatch: pytest.MonkeyPatch, model: Any, *steps: Any) -> list[list[dict[str, Any]]]:
    requests: list[list[dict[str, Any]]] = []

    async def complete(**options: Any) -> Any:
        requests.append(deepcopy(options["messages"]))
        assert len(requests) <= len(steps)
        step = steps[len(requests) - 1]
        if isinstance(step, BaseException):
            raise step
        if options.get("stream") and not isinstance(step, Stream):
            return Stream(step)
        return step

    if isinstance(model, chat.Base):
        monkeypatch.setattr(model.async_client.chat.completions, "create", complete)
    else:
        monkeypatch.setattr(chat.litellm, "acompletion", complete)
    return requests


@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("mode", ["answer", "reasoning", "before_output"])
async def test_retry_only_before_first_fragment(monkeypatch: pytest.MonkeyPatch, model: Any, tools: bool, mode: str) -> None:
    model.bind_tools(Session(), TOOLS)
    first = turn("prefix" if mode == "answer" else "", thought="prefix" if mode == "reasoning" else "")
    requests = scripted(monkeypatch, model, Stream(first, RuntimeError("503")), turn("fresh"))
    answer, tokens = await run(model, True, tools=tools)
    if mode == "before_output":
        assert answer == "fresh" and len(requests) == 2 and tokens == 14
    else:
        assert len(requests) == 1 and answer.count("prefix") == 1 and answer.count("**ERROR**") == 1
        assert tokens == 7


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("summary", [False, True])
@pytest.mark.parametrize("already_retried", [False, True])
async def test_retry_budget_survives_tool_and_summary(monkeypatch: pytest.MonkeyPatch, model: Any, stream: bool, summary: bool, already_retried: bool) -> None:
    model.max_rounds = 0 if summary else 1
    session = Session()
    model.bind_tools(session, TOOLS)
    first = [RuntimeError("503")] if already_retried else []
    requests = scripted(monkeypatch, model, *first, turn(calls=("send",)), RuntimeError("503"), turn("done"))
    answer, tokens = await run(model, stream)
    assert len(requests) == 3 and session.calls == ["send"]
    assert len([item for item in requests[-1] if item.get("role") == "tool"]) == 1
    (continuation,) = [item for item in requests[-1] if item.get("role") == "assistant" and item.get("tool_calls")]
    assert continuation["content"] is None
    assert sum("Exceed max rounds" in (item.get("content") or "") for item in requests[-1]) == int(summary)
    if already_retried:
        assert "**ERROR**" in answer and "done" not in answer and tokens == 7
    else:
        assert answer.endswith("done") and requests[-1] == requests[-2] and tokens == 14


@pytest.mark.parametrize("stream", [False, True])
async def test_failure_while_appending_a_completed_batch_never_retries(monkeypatch: pytest.MonkeyPatch, model: Any, stream: bool) -> None:
    session = Session()
    model.bind_tools(session, TOOLS)
    requests = scripted(monkeypatch, model, turn(calls=("send",)), turn("replayed"))
    monkeypatch.setattr(model, "_append_history_batch", Mock(side_effect=RuntimeError("503 local conversion")))
    answer, tokens = await run(model, stream)
    assert session.calls == ["send"] and len(requests) == 1 and tokens == 7
    assert "**ERROR**" in answer and "replayed" not in answer


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mode", ["pause", "cancel", "task_cancel"])
async def test_control_signals_drain_pending_siblings_and_escape(monkeypatch: pytest.MonkeyPatch, model: Any, stream: bool, mode: str) -> None:
    started = asyncio.Event()
    stopped = asyncio.Event()
    signal = {"pause": MCPInteractionPaused(interaction_id="interaction", revision=1), "cancel": asyncio.CancelledError(), "task_cancel": TaskCanceledException("503 canceled")}[mode]

    async def invoke(name: str, args: Any) -> str:
        if name == "other":
            await started.wait()
            raise signal
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        return "unexpected"

    model.bind_tools(SimpleNamespace(tool_call_async=invoke), TOOLS)
    requests = scripted(monkeypatch, model, turn(calls=("send", "other")))
    with pytest.raises(type(signal)):
        await asyncio.wait_for(run(model, stream), timeout=2)
    assert len(requests) == 1 and stopped.is_set()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mode", ["success", "explicit_rejection", "timeout", "same_id", "duplicate_in_batch"])
async def test_only_independent_new_calls_are_eligible(monkeypatch: pytest.MonkeyPatch, model: Any, stream: bool, mode: str) -> None:
    session = Session({"explicit_rejection": ToolError("fix input"), "timeout": TimeoutError("unknown")}.get(mode))
    model.bind_tools(session, TOOLS)
    first = ("other", "other") if mode == "duplicate_in_batch" else ("other",)
    next_id = "a" if mode == "same_id" else "b"
    requests = scripted(monkeypatch, model, turn(calls=first), turn(calls=("other",), call_id=next_id), turn("done"))
    answer, _ = await run(model, stream)
    if mode in {"success", "explicit_rejection"}:
        assert session.calls == ["other", "other"] and len(requests) == 3 and answer.endswith("done")
    else:
        assert session.calls == ([] if mode == "duplicate_in_batch" else ["other"])
        assert len(requests) == (1 if mode == "duplicate_in_batch" else 2) and "**ERROR**" in answer
    # Reusing the provider for another invocation must not reuse its replay state.
    scripted(monkeypatch, model, turn(calls=("other",)), turn("next"))
    answer, _ = await run(model, stream)
    assert answer.endswith("next")


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("kind", ["local", "mcp"])
async def test_tool_session_text_preserves_unknown_outcome(monkeypatch: pytest.MonkeyPatch, model: Any, stream: bool, kind: str) -> None:
    class FailingTool(ToolBase):
        component_name = "Send"

        def __init__(self) -> None:
            self._param = SimpleNamespace(outputs={})
            self._canvas = SimpleNamespace(is_canceled=lambda: False)

        async def _invoke_async(self, **kwargs: Any) -> str:
            raise TimeoutError("provider unknown")

    async def timeout(*args: Any, **kwargs: Any) -> str:
        raise MCPToolTimeoutError("no acknowledgement")

    server: Any = object.__new__(MCPToolCallSession)
    server._event_loop, server._close, server._mcp_server = asyncio.get_running_loop(), False, SimpleNamespace(id="controlled")
    server._call_mcp_tool = timeout
    callback = Mock()
    model.bind_tools(LLMToolPluginCallSession({"send": server if kind == "mcp" else FailingTool()}, partial(callback)), TOOLS)
    requests = scripted(monkeypatch, model, turn(calls=("send",)), turn(calls=("send",), call_id="new"), turn("replayed"))
    answer, _ = await run(model, stream)
    assert callback.call_count == 1 and len(requests) == 2 and "**ERROR**" in answer
    assert requests[1][-1]["content"].startswith("Timeout calling tool" if kind == "mcp" else TOOL_FAILED)


def bundle_for(model: Any) -> Any:
    bundle: Any = object.__new__(LLMBundle)
    bundle.mdl = model
    bundle.is_tools, bundle.verbose_tool_use, bundle.langfuse = model.is_tools, False, None
    bundle.max_length = 4096
    bundle._record_usage_async = AsyncMock(return_value=True)
    return bundle


@pytest.mark.parametrize("delta", [False, True])
@pytest.mark.parametrize("partial", [False, True])
async def test_error_ends_stream_after_usage_is_recorded(monkeypatch: pytest.MonkeyPatch, model: Any, delta: bool, partial: bool) -> None:
    session = Session()
    model.bind_tools(session, TOOLS)
    bundle = bundle_for(model)
    last = Stream(turn("prefix"), RuntimeError("503")) if partial else turn(thought="reason")
    requests = scripted(monkeypatch, model, turn(calls=("send",)), last, turn("replayed"))
    method = bundle.async_chat_streamly_delta if delta else bundle.async_chat_streamly
    stream = method("", [{"role": "user", "content": "hello"}], {})
    try:
        async for value in stream:
            if "**ERROR**" in value:
                break
        else:
            pytest.fail("Generation did not report a terminal model failure")
        bundle._record_usage_async.assert_awaited_once_with(14)
    finally:
        await stream.aclose()
    assert len(requests) == 2 and session.calls == ["send"]


def component_for(model: Any) -> Any:
    component: Any = object.__new__(LLM)
    component._id = "LLM:retry"
    component._canvas = SimpleNamespace(globals={}, is_canceled=lambda: False, get_component=lambda key: None)
    component._param = LLMParam()
    component._param.max_retries = model.max_retries
    component.imgs = []
    component.chat_mdl = bundle_for(model)
    component._prepare_prompt_variables = lambda: ("system", [{"role": "user", "content": "test"}], {})
    component._prepare_chat_model = AsyncMock()
    return component


@pytest.mark.parametrize("structured", [False, True])
async def test_component_does_not_restart_provider_after_retry_exhaustion(monkeypatch: pytest.MonkeyPatch, model: Any, structured: bool) -> None:
    component = component_for(model)
    if structured:
        component._param.outputs["structured"] = {"properties": {"key": {"type": "string"}}}
    requests = scripted(monkeypatch, model, RuntimeError("503"), RuntimeError("503"), turn("would multiply retries"))
    await component._invoke_async()
    assert len(requests) == 2 and "**ERROR**" in component.error()


async def test_reasoning_only_after_tools_never_restarts_original_prompt(monkeypatch: pytest.MonkeyPatch, model: Any) -> None:
    session = Session()
    model.bind_tools(session, TOOLS)
    component = component_for(model)
    requests = scripted(monkeypatch, model, turn(calls=("send",)), turn(thought="only reasoning"), turn("should not run"))
    msg = [{"role": "system", "content": "system"}, {"role": "user", "content": "question"}]
    pieces = [piece async for piece in component._generate_streamly(msg)]
    assert "**ERROR**" in "".join(pieces) and len(requests) == 2 and session.calls == ["send"]


@pytest.mark.parametrize("provider", ["New API", "MiniMax"])
@pytest.mark.parametrize("stream", [False, True])
async def test_separate_sdk_clients_disable_hidden_retries(monkeypatch: pytest.MonkeyPatch, provider: str, stream: bool) -> None:
    attempts: list[str | None] = []

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(request.headers.get("x-stainless-retry-count"))
        return httpx.Response(503, json={"error": {"message": "temporary"}}, headers={"retry-after-ms": "1"}, request=request)

    intercept_chat(monkeypatch, respond)
    options = {"max_retries": 1, "retry_interval": 0}
    if provider == "New API":
        model = chat.NewAPIChat("controlled", "test-model", "https://controlled.invalid/v1", **options)
        try:
            answer, _ = await run(model, stream, tools=False)
        finally:
            model.client.close()
            await model.async_client.close()
    else:
        model = chat.LiteLLMBase({"api_key": "controlled", "group_id": "group"}, "MiniMax-M2", "https://controlled.invalid/v1", provider="MiniMax", **options)
        try:
            answer, _ = await run(model, stream, tools=False)
        finally:
            await finish_test_logging()
    assert answer.startswith("**ERROR**")
    assert attempts == ["0", "0"]


@pytest.mark.parametrize("tools", [False, True])
async def test_stream_close_after_one_piece_never_restarts(monkeypatch: pytest.MonkeyPatch, model: Any, tools: bool) -> None:
    session = Session()
    model.bind_tools(session, TOOLS)
    response = Stream(turn("piece"), turn(calls=("send",)))
    requests = scripted(monkeypatch, model, response)
    method = model.async_chat_streamly_with_tools if tools else model.async_chat_streamly
    stream = method("", [{"role": "user", "content": "hello"}], {})
    assert await anext(stream) == "piece"
    await stream.aclose()
    assert response.closed and len(requests) == 1 and not session.calls


async def test_interrupted_tool_arguments_are_discarded_before_retry(monkeypatch: pytest.MonkeyPatch, model: Any) -> None:
    session = Session()
    model.bind_tools(session, TOOLS)
    interrupted = Stream(turn(calls=("send",)), RuntimeError("503"))
    requests = scripted(monkeypatch, model, interrupted, turn(calls=("other",)), turn("done"))
    answer, tokens = await run(model, True)
    assert interrupted.closed and requests[0] == requests[1]
    assert answer.endswith("done") and session.calls == ["other"] and tokens == 21


@pytest.mark.parametrize("stream", [False, True])
async def test_cancellation_interrupts_retry_backoff(monkeypatch: pytest.MonkeyPatch, model: Any, stream: bool) -> None:
    session = Session()
    model.bind_tools(session, TOOLS)
    retrying = asyncio.Event()

    def backoff() -> int:
        retrying.set()
        return 60

    monkeypatch.setattr(model, "_get_delay", backoff)
    requests = scripted(monkeypatch, model, turn(calls=("send",)), RuntimeError("503"), turn("unexpected"))
    task = asyncio.create_task(run(model, stream))
    try:
        await asyncio.wait_for(retrying.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert session.calls == ["send"] and len(requests) == 2


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reason", ["length", "content_filter", None, "tool_calls"])
@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("complete", [False, True])
async def test_only_complete_uninterrupted_tool_batches_dispatch(monkeypatch: pytest.MonkeyPatch, model: Any, stream: bool, reason: str | None, parallel: bool, complete: bool) -> None:
    session = Session()
    model.bind_tools(session, TOOLS)
    names = ("send", "other") if parallel else ("send",)
    step = turn(calls=names)
    choice = step.choices[0]
    choice.finish_reason = reason
    choice.message.tool_calls[-1].function.arguments = '{"shot":"take-1"}' if complete else '{"shot":"take-'
    requests = scripted(monkeypatch, model, step, turn("final"))
    answer, tokens = await run(model, stream)
    if reason in {"length", "content_filter"} or not complete:
        assert not session.calls and len(requests) == 1
        assert answer.startswith("**ERROR**") and "take-" not in answer
        assert tokens == 7
    else:
        assert session.calls == list(names) and len(requests) == 2
        assert answer.endswith("final") and tokens == 14


@pytest.mark.parametrize("reason", ["length", "content_filter"])
async def test_finish_only_chunk_blocks_preceding_calls_even_before_usage(monkeypatch: pytest.MonkeyPatch, model: Any, reason: str) -> None:
    session = Session()
    model.bind_tools(session, TOOLS)
    calls, end = turn(calls=("send",)), turn()
    calls.choices[0].finish_reason = None
    end.choices[0].finish_reason = reason
    last = SimpleNamespace(choices=[], usage={"prompt_tokens": 4, "completion_tokens": 5, "total_tokens": 9})
    requests = scripted(monkeypatch, model, Stream(calls, end, last), turn("unexpected"))
    answer, tokens = await run(model, True)
    assert not session.calls and len(requests) == 1
    assert answer.startswith("**ERROR**") and tokens == 9


async def test_stream_sdk_missing_finish_does_not_retry_a_nonresumable_tool(monkeypatch: pytest.MonkeyPatch, model: Any) -> None:
    session = Session()
    model.bind_tools(session, TOOLS)
    attempts = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        frame = response(request, stream=True, names=("send",))
        data = json.loads(frame.text.splitlines()[0].removeprefix("data: "))
        data["choices"][0]["finish_reason"] = None
        data["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"] = '{"shot":"take-'
        return httpx.Response(200, text=f"data: {json.dumps(data)}\n\ndata: [DONE]\n\n", headers={"content-type": "text/event-stream"}, request=request)

    intercept_chat(monkeypatch, respond)
    answer, tokens = await run(model, True)
    assert not session.calls and attempts == 1 and answer.startswith("**ERROR**") and "take-" not in answer
    # LiteLLM strips usage from the tool delta and never publishes the final
    # snapshot after a protocol error. Only charge what reached the driver.
    assert tokens == (0 if isinstance(model, chat.LiteLLMBase) else 5)
