import asyncio
import contextvars
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from unittest.mock import Mock

import pytest

from common import misc_utils
from common.log_ctx import bind_log_context, get_log_context
from common.misc_utils import thread_pool_exec


async def test_thread_pool_exec_isolates_reused_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    request = contextvars.ContextVar("request", default="unset")

    def change_worker(suffix: str, *, fail: bool = False) -> str:
        value = request.get()
        request.set("worker-only")
        if fail:
            raise ValueError(value)
        return value + suffix

    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(misc_utils, "_thread_pool_executor", lambda: pool)
        token = request.set("first")
        assert await thread_pool_exec(change_worker, "!") == "first!"
        assert request.get() == "first"
        request.set("second")
        assert await thread_pool_exec(change_worker, "?", fail=False) == "second?"
        with pytest.raises(ValueError, match=r"^second$"):
            await thread_pool_exec(change_worker, "", fail=True)
        assert request.get() == "second"
        request.reset(token)
        assert await thread_pool_exec(request.get) == "unset"
        # Inspect the underlying thread too, outside the per-call copy.
        assert await asyncio.get_running_loop().run_in_executor(pool, request.get) == "unset"


async def test_thread_pool_exec_concurrent_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = contextvars.ContextVar("tenant", default="unset")
    both_running = threading.Barrier(2, timeout=10)

    def read_tenant(*, suffix: str) -> str:
        both_running.wait()
        return tenant.get() + suffix

    async def call(value: str) -> str:
        tenant.set(value)
        return await thread_pool_exec(read_tenant, suffix="!")

    with ThreadPoolExecutor(max_workers=2) as pool:
        monkeypatch.setattr(misc_utils, "_thread_pool_executor", lambda: pool)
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
