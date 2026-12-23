"""Exercise Home's receiver with the production tool session, including signals with no model delta."""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest

from agent.tools.base import LLMToolPluginCallSession, current_tool_call
from api.apps.llm_app import ChatAgentAdapter
from common.mcp_interactions import MCPInteractionPaused


class LocalTool:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.release = asyncio.Event()
        self.stopped = asyncio.Event()

    async def invoke_async(self, *, value: Any) -> Any:
        active = current_tool_call()
        assert active is not None
        self.calls.append(active.call_id)
        if value == "blocked":
            try:
                await self.release.wait()
            finally:
                self.stopped.set()
        if value == "raise":
            raise RuntimeError("SYNTH_HOME_internal")
        if value == "pause":
            raise MCPInteractionPaused(interaction_id="private", revision=2)
        return value


@pytest.fixture
def home() -> Iterator[tuple[Any, LocalTool]]:
    adapter: Any = object.__new__(ChatAgentAdapter)
    adapter.tenant_id, adapter.output_schema, adapter._prepared_file_ids, adapter._prepared_files = "owner", None, [], []
    canvas = adapter.canvas_mock = adapter._create_canvas_mock()
    tool = LocalTool()
    canvas.tool_names = {"lookup"}
    session = LLMToolPluginCallSession({"lookup": tool}, partial(canvas.tool_use_callback, "chat_agent"), emit=canvas.emit_run_event, component_id="chat_agent")
    adapter._agent_param = SimpleNamespace(sys_prompt="System")
    adapter.agent = SimpleNamespace(
        _param=adapter._agent_param,
        chat_mdl=SimpleNamespace(max_length=4096),
        tools=session.tools_map,
        session=session,
        set_output=lambda *_: None,
        error=lambda: None,
        _prepare_prompt_variables=lambda: ("System", [{"role": "user", "content": "Question"}], {}),
    )
    try:
        yield adapter, tool
    finally:
        canvas._thread_pool.shutdown(wait=True)


@pytest.mark.parametrize("value", [0, False, "", None, [], {}, "ordinary result"])
async def test_result_precedes_provider_failure_without_any_text(home: tuple[Any, LocalTool], value: Any) -> None:
    adapter, tool = home

    async def generate(_: Any) -> AsyncIterator[str]:
        assert await adapter.agent.session.tool_call_async("lookup", {"value": value}) == value
        yield "**ERROR**: SYNTH_HOME_provider"

    adapter.agent._generate_streamly = generate
    events = [m async for m in adapter.chat_with_tools_stream_structured_async("Question")]
    assert [m["type"] for m in events] == ["tool_start", "tool_call", "tool_result", "error"]
    result = events[2]["content"]
    assert tool.calls == [events[1]["content"]["call_id"]] == [result["call_id"]]
    assert result["success"] is True and type(result["result"]) is type(value) and result["result"] == value
    assert "SYNTH_HOME_" not in json.dumps(events)


async def test_no_callback_after_exception_and_no_duplicate_reopening(home: tuple[Any, LocalTool]) -> None:
    adapter, tool = home

    async def generate(_: Any) -> AsyncIterator[str]:
        with pytest.raises(RuntimeError):
            await adapter.agent.session.tool_call_async("lookup", {"value": "raise"})
        duplicate = {"component_id": "chat_agent", "tool": "lookup", "call_id": tool.calls[0]}
        adapter.canvas_mock.emit_run_event("tool_call", {**duplicate, "status": "running"})
        adapter.canvas_mock.emit_run_event("tool_result", {**duplicate, "status": "completed"})
        adapter.canvas_mock.tool_use_callback("chat_agent", "lookup", {}, "SYNTH_HOME_late")
        yield "answer"

    adapter.agent._generate_streamly = generate
    result = await adapter.chat_structured_async("Question")
    assert result["text"] == "answer"
    assert [call["call_id"] for call in result["tool_calls"]] == tool.calls == [end["call_id"] for end in result["tool_results"]]
    assert result["tool_results"][0]["success"] is False
    assert "SYNTH_HOME_" not in json.dumps(result)


async def test_close_at_tool_start_drains_generation(home: tuple[Any, LocalTool]) -> None:
    adapter, tool = home

    async def generate(_: Any) -> AsyncIterator[str]:
        await adapter.agent.session.tool_call_async("lookup", {"value": "blocked"})
        pytest.fail("Closing a suspended stream must not ask for a final answer")
        yield ""

    adapter.agent._generate_streamly = generate
    async with asyncio.timeout(2), aclosing(adapter.chat_with_tools_stream_structured_async("Question")) as stream:
        assert (await anext(stream))["type"] == "tool_start"
        assert (await anext(stream))["type"] == "tool_call"
        assert not tool.release.is_set()
    assert len(tool.calls) == 1 and tool.stopped.is_set()


async def test_pause_is_not_a_tool_result_or_a_model_retry(home: tuple[Any, LocalTool]) -> None:
    adapter, tool = home

    async def generate(_: Any) -> AsyncIterator[str]:
        await adapter.agent.session.tool_call_async("lookup", {"value": "pause"})
        pytest.fail("No model attempt after an approval pause")
        yield ""

    adapter.agent._generate_streamly = generate
    events = []
    with pytest.raises(MCPInteractionPaused):
        async for event in adapter.chat_with_tools_stream_structured_async("Question"):
            events.append(event)
    assert [event["type"] for event in events] == ["tool_start", "tool_call"]
    assert len(tool.calls) == 1 and "private" not in json.dumps(events)


async def test_reused_adapter_discards_finished_turn_and_unbound_callbacks(home: tuple[Any, LocalTool]) -> None:
    adapter, tool = home

    async def generate(_: Any) -> AsyncIterator[str]:
        await adapter.agent.session.tool_call_async("lookup", {"value": len(tool.calls)})
        yield "answer"

    adapter.agent._generate_streamly = generate
    for i in range(2):
        adapter._prepared_file_ids = []
        result = await adapter.chat_structured_async("Question")
        assert [call["call_id"] for call in result["tool_calls"]] == [tool.calls[i]]
        assert [item["result"] for item in result["tool_results"]] == [i]
        assert adapter.canvas_mock._run_events is None
        adapter.canvas_mock.tool_use_callback("chat_agent", "lookup", {}, "SYNTH_HOME_late")
        assert adapter.canvas_mock.tool_events == {}
    assert tool.calls[0] != tool.calls[1]


@pytest.mark.parametrize("private", [{"items": [{"password": "SYNTH_HOME_password"}]}, "Bearer SYNTH_HOME_header", "x" * 3000, {"bad": float("nan")}])
async def test_home_projection_retains_status_without_unsafe_payload(home: tuple[Any, LocalTool], private: Any) -> None:
    adapter, tool = home

    async def generate(_: Any) -> AsyncIterator[str]:
        await adapter.agent.session.tool_call_async("lookup", {"value": private})
        yield "answer"

    adapter.agent._generate_streamly = generate
    result = await adapter.chat_structured_async("Question")
    assert result["tool_calls"] == [{"tool_name": "lookup", "arguments": {}, "call_id": tool.calls[0]}]
    assert result["tool_results"] == [{"tool_name": "lookup", "result": "[hidden]", "success": True, "call_id": tool.calls[0]}]
    assert "SYNTH_HOME_" not in json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("raises", [False, True])
async def test_confirmed_execution_survives_missing_private_projection(home: tuple[Any, LocalTool], raises: bool) -> None:
    adapter, tool = home

    def callback(*args: Any, **kwargs: Any) -> None:
        if raises:
            raise ValueError("SYNTH_HOME_observer")

    async def generate(_: Any) -> AsyncIterator[str]:
        await adapter.agent.session.tool_call_async("lookup", {"value": "ok"})
        yield "answer"

    adapter.agent.session.callback = callback
    adapter.agent._generate_streamly = generate
    events = [m async for m in adapter.chat_with_tools_stream_structured_async("Question")]
    assert [m["type"] for m in events] == ["tool_start", "tool_call", "tool_result", *(["error"] if raises else ["text", "tool_end"])]
    assert events[2]["content"] == {"tool_name": "lookup", "call_id": tool.calls[0], "result": "[hidden]", "success": True}
    assert len(tool.calls) == 1 and "SYNTH_HOME_" not in json.dumps(events)
