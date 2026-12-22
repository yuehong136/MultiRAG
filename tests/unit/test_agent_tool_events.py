"""A tool call is reported while it runs: by the tool session, through the Canvas, to the published viewer."""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from agent.canvas import Canvas
from agent.component.message import Message
from agent.tools.base import LLMToolPluginCallSession, ToolBase, current_tool_call
from api.utils.agent_completion import AgentCompletionAccumulator, normalize_agent_event, public_agent_event
from common import mcp_tool_call_conn
from common.exceptions import TOOL_FAILED, ToolError, tool_failure_text
from common.mcp_tool_call_conn import MCPToolCallSession
from core.utils.redis_conn import REDIS_CONN


class _Session:
    """A tool session that records what it emits, with a trace callback that records what it is given."""

    def __init__(self, tools: dict[str, object]) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.traced: list[tuple[Any, ...]] = []
        self.session = LLMToolPluginCallSession(
            tools,
            lambda *args, **kwargs: self.traced.append(args),  # type: ignore[arg-type]
            emit=lambda event, data: self.events.append((event, data)),
            redact=lambda value: {key: "<redacted>" if key == "secret" else item for key, item in value.items()},
            component_id="Agent:one",
        )


class _ImageTool:
    component_name = "ImageGeneration"

    def expected_output(self, **arguments: Any) -> dict[str, Any]:
        return {"type": "image", "count": 2, "size": arguments.get("size")}

    async def invoke_async(self, **arguments: Any) -> str:
        call = current_tool_call()
        assert call is not None
        await asyncio.sleep(0.01)
        call.files.append({"id": "f" * 32, "name": "image-1.png", "mime_type": "image/png"})
        return "1 image(s) generated"


async def test_call_is_reported_when_it_starts_and_again_when_it_ends() -> None:
    recorded = _Session({"image_generation_0": _ImageTool()})

    assert await recorded.session.tool_call_async("image_generation_0", {"prompt": "a kite", "size": "1536x1024", "secret": "token"}) == "1 image(s) generated"

    (started_event, started), (ended_event, ended) = recorded.events
    assert (started_event, ended_event) == ("tool_call", "tool_result")
    assert started == {
        "call_id": started["call_id"],
        "component_id": "Agent:one",
        "tool": "image_generation_0",
        "tool_type": "ImageGeneration",
        "status": "running",
        "args": {"prompt": "a kite", "size": "1536x1024", "secret": "<redacted>"},
        "expected_output": {"type": "image", "count": 2, "size": "1536x1024"},
    }
    assert ended["call_id"] == started["call_id"] and len(started["call_id"]) == 32
    assert ended["status"] == "completed" and ended["duration_ms"] >= 10
    assert ended["files"] == [{"id": "f" * 32, "name": "image-1.png", "mime_type": "image/png"}]
    # The outcome, never the result itself: that stays in the trace the builder reads afterwards.
    assert "1 image(s) generated" not in json.dumps(ended)
    assert recorded.traced[0][2] == "1 image(s) generated"
    assert current_tool_call() is None


async def test_long_arguments_are_cut_and_say_so() -> None:
    recorded = _Session({"search_0": _ImageTool()})

    await recorded.session.tool_call_async("search_0", {"prompt": "x" * 5000})

    started = recorded.events[0][1]
    assert started["args_truncated"] is True
    assert isinstance(started["args"], str) and len(started["args"]) == 2048


class _FailingTool(ToolBase):
    component_name = "Failing"

    def __init__(self) -> None:  # the base needs a Canvas only to run inside one
        self._param = SimpleNamespace(outputs={}, debug_inputs=[])
        self._canvas = SimpleNamespace(is_canceled=lambda: False)
        self._id = "Failing:one"

    def check_if_canceled(self, message: str = "") -> bool:
        return False

    def set_output(self, key: str, value: Any) -> None:
        self._param.outputs[key] = {"value": value}

    def output(self, key: str | None = None) -> Any:
        return self._param.outputs.get(key, {}).get("value") if key else self._param.outputs


class _FailingAsyncTool(_FailingTool):
    async def _invoke_async(self, **kwargs: Any) -> str:
        raise RuntimeError("provider said no")


class _FailingSyncTool(_FailingTool):
    def _invoke(self, **kwargs: Any) -> str:
        # Runs on a worker thread, which is given the call's context.
        raise RuntimeError("provider said no")


@pytest.mark.parametrize("tool_class", [_FailingAsyncTool, _FailingSyncTool])
async def test_tool_that_raises_is_a_failed_call_and_the_model_reads_only_that_it_failed(tool_class: type[_FailingTool]) -> None:
    tool = tool_class()
    recorded = _Session({"failing_0": tool})

    # The builder sees the exception in the event. Logs retain only its class and the model receives a fixed failure.
    assert await recorded.session.tool_call_async("failing_0", {}) == TOOL_FAILED

    ended = recorded.events[-1][1]
    assert (ended["status"], ended["error"], ended["error_code"]) == ("failed", "RuntimeError: provider said no", "internal_error")
    assert "_ERROR" not in tool.output()


class _RefusingTool(_FailingTool):
    async def _invoke_async(self, **kwargs: Any) -> str:
        raise ToolError("image_ids must be file IDs", code="invalid_arguments")


async def test_failure_a_tool_wrote_for_the_model_is_read_as_written() -> None:
    recorded = _Session({"refusing_0": _RefusingTool()})

    assert await recorded.session.tool_call_async("refusing_0", {}) == "image_ids must be file IDs"

    ended = recorded.events[-1][1]
    assert (ended["status"], ended["error"], ended["error_code"]) == ("failed", "image_ids must be file IDs", "invalid_arguments")


@pytest.mark.parametrize("tool_class", [_FailingAsyncTool, _FailingSyncTool])
async def test_run_as_a_node_of_the_canvas_the_error_is_still_the_nodes(tool_class: type[_FailingTool]) -> None:
    tool = tool_class()

    result = await tool.invoke_async() if tool_class is _FailingAsyncTool else tool.invoke()

    assert result == "provider said no"
    assert tool.output("_ERROR") == "provider said no"


@pytest.mark.parametrize(("name", "arguments", "code"), [("missing_0", {}, "unknown_tool"), ("failing_0", ["not", "an", "object"], "invalid_arguments")])
async def test_call_the_model_got_wrong_says_what_to_correct(name: str, arguments: Any, code: str) -> None:
    recorded = _Session({"failing_0": _FailingAsyncTool()})

    with pytest.raises(ToolError) as raised:
        await recorded.session.tool_call_async(name, arguments)

    assert raised.value.code == code
    # The tool loop turns what is raised into the model's text the same way.
    assert tool_failure_text(raised.value) == str(raised.value)


async def test_error_an_mcp_server_answers_with_is_a_failed_call_the_model_still_reads() -> None:
    answers = {"denied": "MCP server error: quota exceeded", "fine": "42"}

    def tool_call(name: str, arguments: dict[str, Any], timeout: float) -> str:
        # As the session does on its own loop: the outcome belongs to the call made in this context.
        if name == "denied":
            mcp_tool_call_conn._call_failed(answers[name])
        return answers[name]

    server = object.__new__(MCPToolCallSession)
    server.tool_call = tool_call  # type: ignore[method-assign]
    recorded = _Session({"denied": server, "fine": server})

    results = await asyncio.gather(recorded.session.tool_call_async("denied", {}), recorded.session.tool_call_async("fine", {}))

    assert results == ["MCP server error: quota exceeded", "42"]
    ended = {data["tool"]: data for event, data in recorded.events if event == "tool_result"}
    assert (ended["denied"]["status"], ended["denied"]["error"], ended["denied"]["error_code"]) == ("failed", "MCP server error: quota exceeded", "mcp_error")
    assert ended["fine"]["status"] == "completed" and "error" not in ended["fine"]


async def test_call_that_cannot_be_dispatched_is_failed_before_the_error_leaves() -> None:
    class _Broken:
        async def invoke_async(self, **arguments: Any) -> str:
            raise ConnectionError("x" * 900)

    recorded = _Session({"broken_0": _Broken()})

    with pytest.raises(ConnectionError):
        await recorded.session.tool_call_async("broken_0", {})

    assert [event for event, _ in recorded.events] == ["tool_call", "tool_result"]
    assert recorded.events[1][1]["status"] == "failed" and len(recorded.events[1][1]["error"]) == 500
    assert current_tool_call() is None


async def test_session_without_a_stream_stays_silent() -> None:
    traced: list[Any] = []
    session = LLMToolPluginCallSession({"image_generation_0": _ImageTool()}, lambda *args, **kwargs: traced.append(args))  # type: ignore[arg-type]

    assert await session.tool_call_async("image_generation_0", {"prompt": "a kite"}) == "1 image(s) generated"
    assert len(traced) == 1


def test_published_viewer_learns_the_tool_and_its_outcome_only() -> None:
    started = {
        "event": "tool_call",
        "data": {"call_id": "c", "tool": "image_generation_0", "status": "running", "args": {"prompt": "a kite"}, "args_truncated": True, "expected_output": {"type": "image"}},
    }
    ended = {"event": "tool_result", "data": {"call_id": "c", "status": "failed", "duration_ms": 3, "error": "provider wording", "error_code": "moderation_blocked", "files": []}}
    step = {"event": "node_started", "data": {"component_id": "Agent:one", "thoughts": "starting from the prompt", "inputs": {"query": "private"}}}
    answer = {"event": "message", "data": {"content": "args error thoughts"}}

    assert public_agent_event(started)["data"] == {"call_id": "c", "tool": "image_generation_0", "status": "running", "expected_output": {"type": "image"}}
    assert public_agent_event(ended)["data"] == {"call_id": "c", "status": "failed", "duration_ms": 3, "error_code": "moderation_blocked", "files": []}
    assert public_agent_event(step)["data"] == {"component_id": "Agent:one"}
    assert public_agent_event(answer)["data"] == {"content": "args error thoughts"}


def _dsl(*, stream: bool) -> str:
    components = {
        "begin": {"obj": {"component_name": "Begin", "params": {}}, "upstream": [], "downstream": ["Message:answer"]},
        "Message:answer": {"obj": {"component_name": "Message", "params": {"content": ["hello"], "stream": stream}}, "upstream": ["begin"], "downstream": []},
    }
    return json.dumps({"components": components, "path": [], "history": [], "retrieval": [], "graph": {"nodes": [{"id": "Message:answer", "data": {"name": "answer"}}]}})


@pytest.fixture
def canvas_of(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    created: list[Canvas] = []

    def make(*, stream: bool) -> Canvas:
        created.append(Canvas(_dsl(stream=stream), tenant_id="tool-events-unit"))
        return created[-1]

    yield make
    for canvas in created:
        canvas._thread_pool.shutdown(wait=True)


def _kinds(events: list[dict[str, Any]]) -> list[str]:
    return [event["event"] if event["event"] != "message" else f"message:{event['data']['content']}" for event in events]


async def test_what_a_working_node_raises_is_sent_before_the_node_finishes(canvas_of: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    canvas = canvas_of(stream=False)

    async def invoke(self: Message, **kwargs: Any) -> None:
        canvas.emit_run_event("tool_call", {"call_id": "c", "status": "running"})
        await asyncio.sleep(0.01)
        # A synchronous tool reports from a worker thread.
        await asyncio.to_thread(canvas.emit_run_event, "tool_result", {"call_id": "c", "status": "completed"})
        await asyncio.sleep(0.01)
        self.set_output("content", "done")

    monkeypatch.setattr(Message, "_invoke_async", invoke)

    events = [event async for event in canvas.run(query="go")]

    kinds = _kinds(events)
    answer = kinds.index("message:done")
    assert kinds[answer - 3 : answer] == ["node_started", "tool_call", "tool_result"]
    assert kinds[-1] == "workflow_finished"
    reported = next(event for event in events if event["event"] == "tool_call")
    assert reported["message_id"] == canvas.message_id and reported["task_id"] == canvas.task_id
    # Every consumer of a run normalizes and accumulates its events: the new kinds pass both.
    aggregate = AgentCompletionAccumulator()
    for event in events:
        aggregate.add(normalize_agent_event(event))
    assert aggregate.finish()["data"]["content"] == "done"


async def test_streamed_answer_and_tool_calls_keep_the_order_they_happened_in(canvas_of: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    canvas = canvas_of(stream=True)
    seen_tasks: set[asyncio.Task[Any] | None] = set()

    async def stream(self: Message, rand_cnt: str) -> AsyncIterator[str]:
        seen_tasks.add(asyncio.current_task())
        yield "one "
        canvas.emit_run_event("tool_call", {"call_id": "c", "status": "running"})
        await asyncio.sleep(0.01)
        canvas.emit_run_event("tool_result", {"call_id": "c", "status": "completed"})
        seen_tasks.add(asyncio.current_task())
        yield "two"

    monkeypatch.setattr(Message, "_stream", stream)

    events = [event async for event in canvas.run(query="go")]

    kinds = _kinds(events)
    first = kinds.index("message:one ")
    assert kinds[first : first + 4] == ["message:one ", "tool_call", "tool_result", "message:two"]
    assert canvas.get_component_obj("Message:answer").output("content") == "one two"
    # The answer is read by one task from start to end, so a scope its stream opens is closed where it was opened.
    assert len(seen_tasks) == 1


async def test_error_in_a_streamed_answer_still_fails_the_run(canvas_of: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    canvas = canvas_of(stream=True)

    async def stream(self: Message, rand_cnt: str) -> AsyncIterator[str]:
        yield "one"
        raise RuntimeError("model stream broke")

    monkeypatch.setattr(Message, "_stream", stream)

    events: list[dict[str, Any]] = []
    with pytest.raises(RuntimeError, match="model stream broke"):
        async for event in canvas.run(query="go"):
            events.append(event)
    assert "message:one" in _kinds(events)


@pytest.mark.parametrize("stream", [False, True])
async def test_closing_or_cancelling_the_run_stops_the_node_before_leaving(canvas_of: Any, monkeypatch: pytest.MonkeyPatch, stream: bool) -> None:
    canvas = canvas_of(stream=stream)
    stopped: list[str] = []

    async def wait_forever() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append("node")

    async def invoke(self: Message, **kwargs: Any) -> None:
        await wait_forever()

    async def pieces(self: Message, rand_cnt: str) -> AsyncIterator[str]:
        yield "one"
        await wait_forever()

    if stream:
        monkeypatch.setattr(Message, "_stream", pieces)
    else:
        monkeypatch.setattr(Message, "_invoke_async", invoke)

    run = canvas.run(query="go")
    waiting_for = "message:one" if stream else "node_started"
    async for event in run:
        if _kinds([event])[0] == waiting_for and (stream or event["data"]["component_id"] == "Message:answer"):
            break
    if stream:
        # A client that leaves closes the run at the frame it was being sent.
        await run.aclose()
    else:
        # A node at work has no frame to stop at: the run is cancelled where it waits.
        waiting = asyncio.ensure_future(anext(run))
        await asyncio.sleep(0.01)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    assert stopped == ["node"]
