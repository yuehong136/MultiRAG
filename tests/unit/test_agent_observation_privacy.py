"""Payloads belong to the authorized consumer, not diagnostic sinks."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import nullcontext
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent.component import llm
from agent.harness import CanvasRecorder
from agent.tools.base import LLMToolPluginCallSession, ToolBase
from api.apps.llm_app import ChatAgentAdapter
from api.db.services import llm_service
from api.db.services.llm_service import LLMBundle
from api.skills.agent_context import Guidance
from common.log_utils import JsonFormatter, LogFormatter
from common.mcp_tool_call_conn import MCPToolCallSession
from common.token_utils import AgentRunUsage, ChatTokens, agent_run_usage
from core.llm import chat, cv

_PRIVATE = "SYNTH_H0_"


def _check_logs(caplog: pytest.LogCaptureFixture) -> None:
    for record in caplog.records:
        assert _PRIVATE not in repr(record.args)
        assert _PRIVATE not in LogFormatter().format(record)
        assert _PRIVATE not in JsonFormatter().format(record)


def _inputs() -> tuple[str, list[dict[str, Any]]]:
    return Guidance("SYNTH_H0_method", "SYNTH_H0_rules", []).append_to(
        "SYNTH_H0_system",
        [{"role": "assistant", "content": "SYNTH_H0_history"}, {"role": "user", "content": "SYNTH_H0_question SYNTH_H0_attachment"}],
    )


@pytest.mark.parametrize("mode", ["chat", "stream", "delta"])
@pytest.mark.parametrize("outcome", ["success", "error", "cancel"])
@pytest.mark.parametrize("scope", ["component", "canvas", "tools"])
async def test_agent_trace_records_usage_without_payload(monkeypatch: pytest.MonkeyPatch, mode: str, outcome: str, scope: str) -> None:
    start = Mock()
    monkeypatch.setattr(llm_service, "start_langfuse_observation", start)
    bundle: Any = object.__new__(LLMBundle)
    bundle.tenant_id, bundle.llm_name, bundle.trace_context, bundle.langfuse = "owner", "fixture", {"trace_id": "unit"}, object()
    bundle._record_usage_async = AsyncMock(return_value=True)
    bundle.is_tools, bundle.verbose_tool_use = scope == "tools", False
    if scope == "component":
        # ChatAgentAdapter bypasses Canvas.run and an unbound Agent has no tools.
        component: Any = object.__new__(llm.LLM)
        component._canvas = SimpleNamespace(get_tenant_id=lambda: "owner")
        component._param = SimpleNamespace(llm_id="fixture", max_retries=0, delay_after_error=0)
        component.imgs, component.chat_mdl = [], None
        monkeypatch.setattr(llm, "db_connection", nullcontext)
        monkeypatch.setattr(llm, "resolve_model_type", lambda *_args: ["chat"])
        monkeypatch.setattr(llm, "get_model_config_by_type_and_name", lambda *_args: {})
        monkeypatch.setattr(llm, "LLMBundle", Mock(return_value=bundle))
        assert component._load_chat_model()[0] is bundle

    supplied = _inputs()
    seen: list[Any] = []

    async def complete(system: str, history: list[dict[str, Any]], conf: dict[str, Any]) -> tuple[str, int]:
        seen.append((system, history))
        if outcome == "error":
            raise ValueError("SYNTH_H0_provider")
        if outcome == "cancel":
            raise asyncio.CancelledError("SYNTH_H0_cancel")
        return "<think>SYNTH_H0_reasoning</think>SYNTH_H0_answer", ChatTokens(7, 4, 3)

    async def stream(*args: Any) -> AsyncIterator[str | int]:
        yield "SYNTH_H0_partial"
        answer, tokens = await complete(*args)
        yield answer
        yield tokens

    bundle.mdl = SimpleNamespace(is_tools=bundle.is_tools, async_chat=complete, async_chat_streamly=stream, async_chat_with_tools=complete, async_chat_streamly_with_tools=stream)
    run = AgentRunUsage("owner", "session", "user") if scope == "canvas" else None
    token = agent_run_usage.set(run)
    try:
        expected = {"error": ValueError, "cancel": asyncio.CancelledError}
        with pytest.raises(expected[outcome]) if outcome in expected else nullcontext():
            if mode == "chat":
                assert await bundle.async_chat(*supplied) == "SYNTH_H0_answer"
            else:
                method = bundle.async_chat_streamly_delta if mode == "delta" else bundle.async_chat_streamly
                assert "SYNTH_H0_answer" in "".join([item async for item in method(*supplied)])
    finally:
        agent_run_usage.reset(token)

    assert seen == [_inputs()]
    assert _PRIVATE not in repr(start.mock_calls)
    assert start.call_args.kwargs["model"] == "fixture"
    assert start.call_args.kwargs["input"] == {"messages": 2}
    assert start.call_args.kwargs["user_id"] == ("user" if run else None)
    assert start.call_args.kwargs["session_id"] == ("session" if run else None)
    observation = start.return_value
    observation.end.assert_called_once_with()
    if outcome == "success":
        bundle._record_usage_async.assert_awaited_once_with(7)
        assert observation.update.call_args.kwargs["usage_details"] == {"input": 4, "output": 3, "total": 7}
    else:
        bundle._record_usage_async.assert_not_awaited()
        if outcome == "error":
            observation.update.assert_called_once_with(output={"error": "ValueError"})
        else:
            observation.update.assert_not_called()


@pytest.mark.parametrize("backend", ["base", "litellm"])
@pytest.mark.parametrize("stream", [True, False])
async def test_retry_and_final_exception_keep_classification_but_no_payload(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, backend: str, stream: bool) -> None:
    caplog.set_level(logging.DEBUG)
    create = AsyncMock(side_effect=RuntimeError("503 SYNTH_H0_provider"))
    model: Any
    if backend == "base":
        model = object.__new__(chat.Base)
        model.model_name, model.max_retries = "fixture", 1
        model.async_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    else:
        model = chat.LiteLLMBase("fixture", "test-model", provider="OpenAI", max_retries=1)
        monkeypatch.setattr(chat.litellm, "acompletion", create)
    model.base_delay = 0
    if stream:
        answer, _ = [part async for part in model.async_chat_streamly(*_inputs(), {})]
    else:
        answer, _ = await model.async_chat(*_inputs(), {})
    assert "**ERROR**" in answer
    assert create.await_count == 2
    assert "SYNTH_H0_method" in repr(create.await_args)
    _check_logs(caplog)
    assert "Attempt 1/1" in caplog.text and "code=" in caplog.text


@pytest.mark.parametrize("fail", [True, False])
async def test_tool_callback_and_provider_failures_preserve_authorized_events(caplog: pytest.LogCaptureFixture, fail: bool) -> None:
    caplog.set_level(logging.DEBUG)
    adapter: Any = object.__new__(ChatAgentAdapter)
    adapter.tenant_id = "owner"
    canvas = adapter._create_canvas_mock()
    canvas.tool_names = {"search"}
    events: list[dict[str, Any]] = []

    class Tool(ToolBase):
        component_name = "Search"

        def __init__(self) -> None:
            self._param = SimpleNamespace(outputs={})
            self._canvas = SimpleNamespace(is_canceled=lambda: False)

        async def _invoke_async(self, **kwargs: Any) -> str:
            assert kwargs["query"] == "SYNTH_H0_args"
            if fail:
                raise RuntimeError("SYNTH_H0_tool_exception")
            return "SYNTH_H0_result"

    try:
        session = LLMToolPluginCallSession({"search": Tool()}, partial(canvas.tool_use_callback, "Agent:one"), emit=lambda _, data: events.append(data))
        await session.tool_call_async("search", {"query": "SYNTH_H0_args"})
        assert "SYNTH_H0_args" in repr(canvas.tool_events)
        assert ("SYNTH_H0_tool_exception" in repr(events)) is fail
        assert ("SYNTH_H0_result" in repr(canvas.tool_events)) is not fail
        assert events[1]["status"] == ("failed" if fail else "completed")
        _check_logs(caplog)
        assert events[0]["call_id"] in caplog.text and "elapsed=" in caplog.text
    finally:
        canvas._thread_pool.shutdown(wait=True)


async def test_mcp_server_log_text_is_only_for_the_authorized_callback(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    session: Any = object.__new__(MCPToolCallSession)
    session._mcp_server, session._recent_logs = SimpleNamespace(id="fixture"), []
    await session._on_logging(SimpleNamespace(level="error", data="SYNTH_H0_server_log"))
    assert session._recent_logs == ["[error] SYNTH_H0_server_log"]
    _check_logs(caplog)
    assert "fixture" in caplog.text


async def test_recorder_filters_nested_private_fields_usage_and_projection_exceptions(caplog: pytest.LogCaptureFixture) -> None:
    recorder = CanvasRecorder(tenant_id="tenant", owner_id="user", project=lambda _, data: data)
    async with recorder.turn("tenant", "user") as record:
        record({"event": "message", "data": {"content": "approved", "nested": [{"sys.query": "SYNTH_H0_query", "reasoning-content": "SYNTH_H0_reasoning", "arguments": "SYNTH_H0_args"}]}})
        record({"event": "workflow_finished", "data": {"usage": {"calls": 1, "total_tokens": 7, "extra": "SYNTH_H0_extra"}}})
    assert recorder.trace is not None
    assert "approved" in repr(recorder.trace.replay())
    assert recorder.trace.metrics()["usage"] == {"calls": 1, "total_tokens": 7}
    assert _PRIVATE not in repr(recorder.trace.replay())

    def broken(*_: Any) -> dict[str, Any]:
        raise ValueError("SYNTH_H0_projection")

    recorder = CanvasRecorder(tenant_id="tenant", owner_id="user", project=broken)
    async with recorder.turn("tenant", "user") as record:
        record({"event": "message", "data": {}})
    assert recorder.trace is None and recorder.error is not None
    assert _PRIVATE not in repr(recorder.error)
    _check_logs(caplog)


@pytest.mark.parametrize("stream", [True, False])
async def test_vision_history_is_sent_only_to_the_model(caplog: pytest.LogCaptureFixture, stream: bool) -> None:
    caplog.set_level(logging.DEBUG)
    create = AsyncMock(side_effect=ValueError("SYNTH_H0_provider"))
    model: Any = object.__new__(cv.Zhipu4V)
    model.model_name = "test"
    model.async_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    model._form_history = lambda _system, history, _images: history
    if stream:
        assert "**ERROR**" in await anext(model.async_chat_streamly(*_inputs(), {}))
    else:
        with pytest.raises(ValueError, match="SYNTH_H0_provider"):
            await model.async_chat(*_inputs(), {})
    assert "SYNTH_H0_attachment" in repr(create.await_args)
    _check_logs(caplog)


async def test_agent_retrieval_failure_keeps_query_out_of_logs(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from api.apps import llm_app

    db = AsyncMock(spec=llm_app.AsyncSession)
    db.run_sync.return_value = {}
    retrieve = AsyncMock(side_effect=RuntimeError("SYNTH_H0_question"))
    monkeypatch.setattr(llm_app, "Tavily", Mock())
    monkeypatch.setattr(llm_app, "thread_pool_exec", retrieve)
    messages = [{"role": "user", "content": "SYNTH_H0_question"}]
    assert await llm_app.prepare_knowledge_context(db, messages, "fixture", "tenant", "model") == ""
    assert retrieve.await_args.args[-1] == "SYNTH_H0_question"
    _check_logs(caplog)
    assert "RuntimeError" in caplog.text


async def test_default_recording_retains_counts_without_payloads() -> None:
    recorder = CanvasRecorder(tenant_id="tenant", owner_id="user")
    async with recorder.turn("tenant", "user") as record:
        record({"event": "node_started", "data": {"component_id": "Agent:one", "inputs": _inputs(), "thoughts": "SYNTH_H0_reasoning"}})
        record({"event": "tool_result", "data": {"call_id": "fixture", "args": "SYNTH_H0_args", "result": "SYNTH_H0_result"}})
        record({"event": "message", "data": {"content": "SYNTH_H0_answer"}})
        record({"event": "workflow_finished", "data": {"usage": {"calls": 2, "total_tokens": 7, "raw": "SYNTH_H0_raw"}}})
    assert recorder.trace is not None
    assert recorder.trace.metrics()["usage"] == {"calls": 2, "total_tokens": 7}
    assert _PRIVATE not in repr(recorder.trace.replay()) and "fixture" in repr(recorder.trace.replay())
