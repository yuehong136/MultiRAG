"""Exercise recording at the Canvas generator with a controlled model and tool session."""

import json
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent.canvas import Canvas
from agent.component.message import Message
from agent.harness import CanvasRecorder, CanvasTrace
from agent.tools.base import LLMToolPluginCallSession
from common.exceptions import TaskCanceledException
from common.token_utils import agent_run_usage
from core.utils.redis_conn import REDIS_CONN
from tests.support.agent_update_release import message_dsl
from tests.support.canvas_path_reset import paused_dsl


@pytest.fixture
def canvas(monkeypatch: pytest.MonkeyPatch) -> Iterator[Canvas]:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    dsl = message_dsl("{sys.query}")
    dsl["components"]["Message:answer"]["obj"]["params"]["stream"] = True
    recorder = CanvasRecorder(tenant_id="tenant", owner_id="tenant")
    run = Canvas(json.dumps(dsl), tenant_id="tenant", event_recorder=recorder)
    try:
        yield run
    finally:
        run._thread_pool.shutdown(wait=True)


def _trace(canvas: Canvas) -> CanvasTrace:
    assert canvas._event_recorder is not None
    trace = canvas._event_recorder.trace
    assert trace is not None
    return trace


async def test_replay_is_detached_scoped_and_never_calls_model_or_tool(canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class Tool:
        component_name = "Search"

        async def invoke_async(self, **arguments: Any) -> str:
            calls.append("tool")
            return "private-tool-result"

    async def stream(self: Message, rand_cnt: str) -> AsyncIterator[str]:
        calls.append("model")
        usage = agent_run_usage.get()
        assert usage is not None
        usage.record(2, 1, 3)
        yield "private-model-output"
        session = LLMToolPluginCallSession({"search": Tool()}, lambda *args, **kwargs: None, emit=canvas.emit_run_event, redact=lambda value: value, component_id="Message:answer")
        yield await session.tool_call_async("search", {"prompt": "private-input", "api_key": "private-key"})

    monkeypatch.setattr(Message, "_stream", stream)
    actual = [ev async for ev in canvas.run(query="private-query", inputs={"secret": "private-secret"})]
    trace = _trace(canvas)
    frames = trace.replay()
    assert [ev["event"] for ev in frames] == [ev["event"] for ev in actual]
    assert [ev["clock"] for ev in frames] == list(range(1, len(actual) + 1))
    assert "private-" not in json.dumps(frames)
    assert trace.outcome == "completed"
    assert trace.metrics()["usage"]["total_tokens"] == 3
    assert trace.metrics()["events"]["tool_result"] == 1
    assert trace.replay(after=2, until=4) == frames[2:4]
    assert trace.replay(node="Message:answer", event="node_started")
    message = trace.replay(event="message")[0]["clock"]
    tool = trace.replay(event="tool_result")[0]["clock"]
    fork = trace.fork({message: {"text": "alternate"}, tool: {"result": "substitute"}})
    assert fork.trace_id != trace.trace_id and fork.parent == trace.trace_id
    assert trace.diff(fork) == [message, tool]
    frames.clear()
    assert fork.replay(event="message")[0]["data"]["output"]["text"] == "alternate"
    assert "output" not in trace.replay(event="tool_result")[0]["data"]
    with pytest.raises(ValueError):
        trace.fork({1: {"patch": "invalid"}})
    assert calls == ["model", "tool"]


async def test_opt_in_projection_and_scope_checks(canvas: Canvas) -> None:
    def project(kind: str, data: dict[str, Any]) -> dict[str, Any]:
        assert "inputs" not in data
        return {"answer": data.get("content"), "nested": {"api-key": "secret-value", "authorization": "secret-value"}, "input": {"type": "PersonData", "value": "secret-value"}}

    canvas._event_recorder = CanvasRecorder(tenant_id="tenant", owner_id="tenant", project=project)
    _ = [ev async for ev in canvas.run(query="approved")]
    first = _trace(canvas)
    assert first.replay(event="message")[0]["data"]["output"]["answer"] == "approved"
    assert "secret-value" not in json.dumps(first.replay())
    _ = [ev async for ev in canvas.run(query="other")]
    assert first.trace_id != _trace(canvas).trace_id
    for tenant, owner in [("foreign", "tenant"), ("tenant", "foreign")]:
        canvas._event_recorder = CanvasRecorder(tenant_id=tenant, owner_id=owner)
        with pytest.raises(PermissionError):
            _ = [ev async for ev in canvas.run(query="forbidden")]


async def test_early_close_and_errors_remain_observable(canvas: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    run = canvas.run(query="stop")
    await anext(run)
    await run.aclose()
    assert _trace(canvas).outcome == "cancelled"
    with pytest.raises(ValueError, match="chat_template_kwargs"):
        _ = [ev async for ev in canvas.run(chat_template_kwargs=42)]
    assert _trace(canvas).outcome == "failed"
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: True)
    with pytest.raises(TaskCanceledException):
        _ = [ev async for ev in canvas.run(query="cancel")]
    assert _trace(canvas).outcome == "cancelled"


async def test_bad_projection_never_retries_or_exposes_partial_recording(canvas: Canvas) -> None:
    recorder = CanvasRecorder(tenant_id="tenant", owner_id="tenant", project=lambda kind, data: {"invalid": object()})
    canvas._event_recorder = recorder
    events = [ev async for ev in canvas.run(query="safe")]
    assert events[-1]["event"] == "workflow_finished"
    assert recorder.trace is None and isinstance(recorder.error, TypeError)
    canvas._event_recorder = None
    alternate = CanvasRecorder(tenant_id="tenant", owner_id="tenant")
    _ = [ev async for ev in canvas.run(query="default", event_recorder=alternate)]
    assert alternate.trace is None


async def test_pause_roundtrip_and_restore_respects_original_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    recorder = CanvasRecorder(tenant_id="tenant", owner_id="tenant")
    workflow = Canvas(json.dumps(paused_dsl()), tenant_id="tenant", event_recorder=recorder)
    try:
        _ = [ev async for ev in workflow.run(query="private-query")]
        trace = _trace(workflow)
        assert trace.outcome == "interrupted"
        assert trace.replay()[-1]["event"] == "user_inputs"
        assert str(trace.trace_id) not in str(workflow)
        client = AsyncMock()
        client.set.return_value = True
        await trace.save(client, ttl=42)
        key, payload = client.set.call_args.args
        assert client.set.call_args.kwargs == {"nx": True, "ex": 42}
        assert "private-query" not in payload and "tenant" not in key
        client.get.return_value = payload
        loaded = await CanvasTrace.load(client, trace.trace_id, tenant_id="tenant", owner_id="tenant")
        assert loaded.diff(trace) == []
        # Even a misrouted reply from the storage layer cannot cross scopes.
        with pytest.raises(LookupError):
            await CanvasTrace.load(client, trace.trace_id, tenant_id="tenant", owner_id="other")
        client.set.return_value = False
        with pytest.raises(FileExistsError):
            await trace.save(client)
        _ = [ev async for ev in workflow.run(query="confirm", inputs={"approval": {"value": "yes"}})]
        resumed = _trace(workflow)
        assert resumed.trace_id != trace.trace_id
        assert resumed.replay(node="Message:approved") and not resumed.replay(node="Message:draft")
    finally:
        workflow._thread_pool.shutdown(wait=True)
