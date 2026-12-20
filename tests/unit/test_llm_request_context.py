"""Trusted Canvas request identifiers survive provider dispatch and leave no ambient state."""

import asyncio
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from agent.canvas import Canvas
from agent.component.message import Message
from common.llm_request_context import current_llm_user, reset_llm_request_context, set_llm_request_context
from common.misc_utils import thread_pool_exec
from core.llm import chat
from core.utils.redis_conn import REDIS_CONN
from tests.support.agent_update_release import message_dsl


def test_nested_context_and_explicit_user_precedence() -> None:
    model = chat.LiteLLMBase("fixture", "test-model", provider="OpenAI", max_retries=0)
    assert "user" not in model._construct_completion_args([], False, False)
    outer = set_llm_request_context(None, "owner")
    try:
        assert current_llm_user() == "owner"
        inner = set_llm_request_context("s" * 200, "owner")
        try:
            assert model._construct_completion_args([], True, False)["user"] == "s" * 128
            assert model._construct_completion_args([], False, False, user="override")["user"] == "override"
            assert model._construct_completion_args([], False, False, user="")["user"] == ""
        finally:
            reset_llm_request_context(inner)
        assert current_llm_user() == "owner"
    finally:
        reset_llm_request_context(outer)
    reset_llm_request_context(outer)
    assert current_llm_user() is None


@pytest.mark.parametrize("sync_component", [False, True])
async def test_parallel_canvas_runs_forward_only_bound_identifiers(monkeypatch: pytest.MonkeyPatch, sync_component: bool) -> None:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    model = chat.LiteLLMBase("fixture", "test-model", provider="OpenAI", max_retries=0)
    sent: list[tuple[str, str, str | None, str | None]] = []

    async def create(**kwargs: Any) -> Any:
        await asyncio.sleep(0)
        sent.append((kwargs["messages"][-1]["content"], kwargs["user"], await thread_pool_exec(current_llm_user), await asyncio.to_thread(current_llm_user)))
        message = SimpleNamespace(content="answer", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")], usage=SimpleNamespace(prompt_tokens=2, completion_tokens=1, total_tokens=3))

    async def invoke(self: Message, **kwargs: Any) -> None:
        answer, _ = await model.async_chat("", [{"role": "user", "content": self._canvas.globals["sys.query"]}], {})
        self.set_output("content", answer)

    monkeypatch.setattr(chat.litellm, "acompletion", create)

    def sync_invoke(self: Message, **kwargs: Any) -> None:
        asyncio.run(invoke(self, **kwargs))

    if sync_component:
        monkeypatch.setattr(Message, "_invoke_async", None)
        monkeypatch.setattr(Message, "_invoke", sync_invoke)
    else:
        monkeypatch.setattr(Message, "_invoke_async", invoke)

    async def run(owner: str, session: str | None) -> None:
        canvas = Canvas(json.dumps(message_dsl("{sys.query}")), tenant_id=owner, canvas_id="agent")
        canvas.artifact_session_id = session
        with canvas._thread_pool:
            async for _ in canvas.run(query=owner, user_id="untrusted", session_id="untrusted"):
                assert current_llm_user() is None
        assert await thread_pool_exec(current_llm_user) is None

    await asyncio.gather(run("a", "session-a"), run("b", "session-b"), run("c", None))
    assert sorted(sent) == [("a", "session-a", "session-a", "session-a"), ("b", "session-b", "session-b", "session-b"), ("c", "c", "c", "c")]


@pytest.mark.parametrize("error", [asyncio.CancelledError, RuntimeError])
async def test_stream_exit_restores_outer_context(monkeypatch: pytest.MonkeyPatch, error: type[BaseException]) -> None:
    async def events(self: Canvas, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        assert current_llm_user() == "session"
        yield {"event": "started", "data": {}}
        assert current_llm_user() == "session"
        raise error

    monkeypatch.setattr(Canvas, "_run_impl", events)
    canvas = Canvas(json.dumps(message_dsl("{sys.query}")), tenant_id="owner", canvas_id="agent")
    canvas.artifact_session_id = "session"
    outer = set_llm_request_context("outer")
    try:
        with canvas._thread_pool, pytest.raises(error):
            async for _ in canvas.run():
                assert current_llm_user() == "outer"
        assert current_llm_user() == "outer"
    finally:
        reset_llm_request_context(outer)
