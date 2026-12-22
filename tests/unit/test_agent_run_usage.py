"""Provider usage snapshots, turn isolation and per-turn MCP ownership."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent.canvas import Canvas
from agent.component import agent_with_tools
from agent.component.llm import LLM
from agent.component.message import Message
from api.db.services import llm_service
from api.db.services.llm_service import LLMBundle
from common.token_utils import AgentRunUsage, ChatTokens, agent_run_usage, chat_tokens_from_response
from core.llm import chat
from core.utils.redis_conn import REDIS_CONN
from tests.support.agent_update_release import message_dsl


def test_usage_accepts_alternate_keys_and_discards_inconsistent_splits() -> None:
    tokens = chat_tokens_from_response({"usage": {"input_tokens": 4, "output_tokens": "6"}})
    assert (tokens.prompt, tokens.completion, int(tokens)) == (4, 6, 10)
    tokens = chat_tokens_from_response({"usage": {"promptTokens": 2, "completionTokens": 5, "totalTokens": 7}})
    assert (tokens.prompt, tokens.completion, int(tokens)) == (2, 5, 7)
    tokens = chat_tokens_from_response(SimpleNamespace(usage=SimpleNamespace(totalTokens=11)))
    assert (tokens.prompt, tokens.completion, int(tokens)) == (0, 0, 11)
    tokens = chat_tokens_from_response({"usage": {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 17}})
    assert (tokens.prompt, tokens.completion, int(tokens)) == (0, 0, 17)


class Stream:
    def __init__(self, *chunks: Any) -> None:
        self.chunks = chunks

    async def __aenter__(self) -> "Stream":
        return self

    async def __aexit__(self, *args: Any) -> None:
        pass

    async def __aiter__(self) -> AsyncIterator[Any]:
        for chunk in self.chunks:
            yield chunk


@pytest.mark.parametrize("backend", ["base", "litellm"])
@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("stream", [False, True])
async def test_driver_totals_count_one_snapshot_per_round(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, backend: str, tools: bool, stream: bool) -> None:
    caplog.set_level(logging.DEBUG)
    requests: list[dict[str, Any]] = []

    async def create(**kwargs: Any) -> Any:
        requests.append(kwargs)
        first_round = tools and len(requests) == 1
        if first_round:
            calls = [SimpleNamespace(index=0, id="call", type="function", function=SimpleNamespace(name="lookup", arguments='{"query":"SYNTH_H0_arguments"}'))]
        else:
            calls = None
        message = SimpleNamespace(content=None if calls else "answer", tool_calls=calls)
        choice = SimpleNamespace(message=message, delta=message, finish_reason="stop")
        usage = SimpleNamespace(prompt_tokens=5, completion_tokens=3, total_tokens=8)
        if stream:
            return Stream(SimpleNamespace(choices=[choice], usage=None), SimpleNamespace(choices=[], usage=usage), SimpleNamespace(choices=[], usage=usage))
        return SimpleNamespace(choices=[choice], usage=usage)

    model: Any
    if backend == "litellm":
        model = chat.LiteLLMBase("fixture", "test-model", provider="OpenAI", max_retries=0, max_rounds=1)
        monkeypatch.setattr(chat.litellm, "acompletion", create)
    else:
        model = object.__new__(chat.Base)
        model.model_name, model.max_retries, model.max_rounds = "test-model", 0, 1
        model.async_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    if tools:
        model.bind_tools(SimpleNamespace(tool_call_async=AsyncMock(return_value="SYNTH_H0_result")), [{"type": "function", "function": {"name": "lookup", "description": "SYNTH_H0_schema"}}])
    history = [{"role": "user", "content": "SYNTH_H0_question"}]
    if stream:
        method = model.async_chat_streamly_with_tools if tools else model.async_chat_streamly
        *parts, tokens = [part async for part in method("", history, {})]
        assert "answer" in parts
        if backend == "litellm":
            assert all(request["stream_options"]["include_usage"] for request in requests)
    else:
        method = model.async_chat_with_tools if tools else model.async_chat
        answer, tokens = await method("", history, {})
        assert "answer" in answer
    assert len(requests) == (2 if tools else 1)
    assert "SYNTH_H0_question" in repr(requests[0])
    assert "SYNTH_H0_" not in caplog.text
    assert isinstance(tokens, ChatTokens)
    usage = AgentRunUsage("owner", "session", "user")
    marker = agent_run_usage.set(usage)
    try:
        LLMBundle._report_chat_usage(tokens)
        LLMBundle._report_chat_usage(ChatTokens(0))
    finally:
        agent_run_usage.reset(marker)
    assert usage.snapshot()["calls"] == len(requests)
    assert (tokens.prompt, tokens.completion, int(tokens)) == ((10, 6, 16) if tools else (5, 3, 8))


@pytest.mark.parametrize("mode", ["chat", "stream", "delta"])
async def test_canvas_attributes_and_totals_are_isolated_between_turns(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    start = Mock()
    monkeypatch.setattr(llm_service, "start_langfuse_observation", start)

    async def stream(*args: Any, **kwargs: Any) -> AsyncIterator[str | int]:
        yield "answer"
        yield ChatTokens(7, 4, 3)

    bundle: Any = object.__new__(LLMBundle)
    bundle.tenant_id = "owner"
    bundle.mdl = SimpleNamespace(async_chat=AsyncMock(return_value=("answer", ChatTokens(7, 4, 3))), async_chat_streamly=stream)
    bundle.llm_name, bundle.is_tools, bundle.verbose_tool_use, bundle.trace_context, bundle.langfuse = "fixture", False, False, {}, object()
    bundle._record_usage_async = AsyncMock(return_value=True)

    async def invoke(self: Message, **kwargs: Any) -> None:
        if mode == "chat":
            assert await bundle.async_chat("system", []) == "answer"
        else:
            method = bundle.async_chat_streamly_delta if mode == "delta" else bundle.async_chat_streamly
            assert [text async for text in method("system", [])] == ["answer"]
        await asyncio.gather(*(asyncio.to_thread(bundle._report_chat_usage, 2) for _ in range(3)))
        self.set_output("content", "answer")

    monkeypatch.setattr(Message, "_invoke_async", invoke)

    async def run(session_id: str) -> None:
        canvas = Canvas(json.dumps(message_dsl("{sys.query}")), tenant_id="owner", canvas_id="agent")
        canvas.artifact_session_id = session_id
        with canvas._thread_pool:
            for turn in ("first", "second"):
                counts = []
                async for event in canvas.run(query=turn, user_id="untrusted"):
                    assert agent_run_usage.get() is None
                    if "usage" in event["data"]:
                        assert event["event"] == "workflow_finished"
                        counts.append(event["data"]["usage"])
                assert counts == [{"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 13, "calls": 4}]

    await asyncio.gather(run("session-a"), run("session-b"))
    assert bundle._record_usage_async.await_count == 4
    assert sorted(call.kwargs["session_id"] for call in start.call_args_list) == ["session-a", "session-a", "session-b", "session-b"]
    assert all(call.kwargs["user_id"] == "owner" for call in start.call_args_list)
    assert all(call.kwargs["usage_details"] == {"input": 4, "output": 3, "total": 7} for call in start.return_value.update.call_args_list)
    assert start.return_value.end.call_count == 4


@pytest.mark.parametrize("outcome", ["disconnect", "success", "startup-error", "cancel"])
async def test_mcp_sessions_owned_by_run_even_on_partial_startup(monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    sessions: list[Any] = []
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    monkeypatch.setattr(LLM, "_load_chat_model", lambda self: (Mock(), None))
    monkeypatch.setattr(agent_with_tools, "db_connection", lambda: nullcontext(None))
    monkeypatch.setattr(agent_with_tools.MCPServerService, "get_by_id", lambda db, key: SimpleNamespace(id=key, variables={}))
    monkeypatch.setattr(agent_with_tools, "resolve_mcp_credential_provider", lambda **kwargs: None)

    def session(server: Any, *args: Any, **kwargs: Any) -> Any:
        if server.id == "b" and outcome == "startup-error":
            raise RuntimeError("startup")
        client = SimpleNamespace(_mcp_server=server, delegated_resource_name=None, wait_ready=Mock(return_value=True), close=AsyncMock())
        sessions.append(client)
        return client

    monkeypatch.setattr(agent_with_tools, "MCPToolCallSession", session)
    dsl = message_dsl("{sys.query}")
    tools = {"lookup": {"name": "lookup", "description": "lookup", "inputSchema": {"type": "object", "properties": {}}}}
    params = {"llm_id": "fixture", "mcp": [{"mcp_id": key, "tools": tools} for key in ["a", "b"]]}
    dsl["components"]["Agent:test"] = {"obj": {"component_name": "Agent", "params": params}, "upstream": [], "downstream": []}
    canvas = Canvas(json.dumps(dsl), tenant_id="owner")
    assert not sessions
    with canvas._thread_pool:
        events = canvas.run(query="question")
        if outcome == "startup-error":
            with pytest.raises(RuntimeError, match="startup"):
                await anext(events)
            assert len(sessions) == 1
        else:
            assert (await anext(events))["event"] == "workflow_started"
            assert len(sessions) == 2
            tools_map = canvas.get_component_obj("Agent:test").tools
            assert {item.original_name for item in tools_map.values()} == {"lookup"}
            assert {item.mcp_server_id for item in tools_map.values()} == {"a", "b"}
            if outcome == "success":
                assert [event async for event in events][-1]["event"] == "workflow_finished"
            elif outcome == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await events.athrow(asyncio.CancelledError())
            else:
                await asyncio.create_task(events.aclose())
        await events.aclose()
    for client in sessions:
        client.close.assert_awaited_once_with()
    assert agent_run_usage.get() is None
