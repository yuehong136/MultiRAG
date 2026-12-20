import asyncio
import contextvars
import threading
from functools import partial
from unittest.mock import Mock

import pytest

from common.log_ctx import bind_log_context, get_log_context
from common.misc_utils import thread_pool_exec


async def test_thread_pool_exec_isolates_workers() -> None:
    request = contextvars.ContextVar("request", default="unset")

    def change_worker(suffix: str, *, fail: bool = False) -> str:
        value = request.get()
        request.set("worker-only")
        if fail:
            raise ValueError(value)
        return value + suffix

    first_worker = await thread_pool_exec(threading.current_thread)
    assert await thread_pool_exec(threading.current_thread) is not first_worker
    token = request.set("first")
    try:
        assert await thread_pool_exec(change_worker, "!") == "first!"
        assert request.get() == "first"
        request.set("second")
        assert await thread_pool_exec(change_worker, "?", fail=False) == "second?"
        with pytest.raises(ValueError, match=r"^second$"):
            await thread_pool_exec(change_worker, "", fail=True)
        assert request.get() == "second"
    finally:
        request.reset(token)
    assert await thread_pool_exec(request.get) == "unset"


async def test_thread_pool_exec_cancel_does_not_join_worker_on_loop() -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    finished = asyncio.Event()

    def wait_for_release() -> None:
        loop.call_soon_threadsafe(started.set)
        release.wait(timeout=5)
        loop.call_soon_threadsafe(finished.set)

    task = asyncio.create_task(thread_pool_exec(wait_for_release))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not finished.is_set()
    finally:
        release.set()
        await asyncio.wait_for(finished.wait(), timeout=5)


async def test_thread_pool_exec_concurrent_requests() -> None:
    tenant = contextvars.ContextVar("tenant", default="unset")
    both_running = threading.Barrier(2, timeout=10)

    def read_tenant(*, suffix: str) -> str:
        both_running.wait()
        return tenant.get() + suffix

    async def call(value: str) -> str:
        tenant.set(value)
        return await thread_pool_exec(read_tenant, suffix="!")

    assert await asyncio.gather(call("a"), call("b")) == ["a!", "b!"]
    assert tenant.get() == "unset"


async def test_sync_agent_tool_receives_log_context() -> None:
    from agent.tools.base import LLMToolPluginCallSession

    class Tool:
        def invoke(self, *, text: str) -> tuple[str, dict[str, str], int]:
            return text, get_log_context(), threading.get_ident()

    session = LLMToolPluginCallSession({"echo": Tool()}, partial(Mock()))
    bind_log_context(request_id="request", tenant_id="tenant", doc_id="doc")
    text, fields, worker = await session.tool_call_async("echo", {"text": "hello"})
    assert text == "hello"
    assert fields == {"request_id": "request", "tenant_id": "tenant", "doc_id": "doc"}
    assert worker != threading.get_ident()
