import asyncio
import contextvars
import runpy
import threading
from typing import Any

import pytest

from common import misc_utils


async def test_long_time_context_and_exception_isolation() -> None:
    marker = contextvars.ContextVar("request", default="unset")

    def worker(prefix: str, *, suffix: str) -> str:
        assert threading.current_thread().name.startswith("long-time")
        previous = marker.get()
        marker.set("changed")
        return prefix + previous + suffix

    token = marker.set("first")
    try:
        assert await misc_utils.thread_pool_exec_long_time(worker, "<", suffix=">") == "<first>"
        assert marker.get() == "first"
    finally:
        marker.reset(token)
    assert await misc_utils.thread_pool_exec_long_time(worker, "[", suffix="]") == "[unset]"
    with pytest.raises(ZeroDivisionError):
        await misc_utils.thread_pool_exec_long_time(divmod, 1, 0)


@pytest.mark.parametrize("configured,workers", [(None, 1), ("2", 2)])
async def test_limit_queue_cancellation_and_unrelated_work(monkeypatch: pytest.MonkeyPatch, configured: str | None, workers: int) -> None:
    if configured is None:
        monkeypatch.delenv("LONG_TIME_THREAD_POOL_WORKERS", raising=False)
    else:
        monkeypatch.setenv("LONG_TIME_THREAD_POOL_WORKERS", configured)
    module: dict[str, Any] = runpy.run_path(misc_utils.__file__)
    submit = module["thread_pool_exec_long_time"]
    entered = [threading.Event() for _ in range(workers)]
    release = threading.Event()
    queued = threading.Event()

    def blocking(signal: threading.Event) -> None:
        signal.set()
        assert release.wait(10)

    active = [asyncio.create_task(submit(blocking, signal)) for signal in entered]
    try:
        assert all(await asyncio.gather(*(asyncio.to_thread(signal.wait, 3) for signal in entered)))
        pending = asyncio.create_task(submit(queued.set))
        await asyncio.sleep(0)
        assert await asyncio.wait_for(asyncio.to_thread(lambda: True), timeout=2)
        assert await asyncio.wait_for(misc_utils.thread_pool_exec(lambda: True), timeout=2)
        assert not pending.done() and not queued.is_set()
        pending.cancel()
        active[0].cancel()
        for task in (pending, active[0]):
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2)
        # Cancelling the waiter does not free a worker that is still doing I/O.
        followup = asyncio.create_task(submit(threading.get_ident))
        await asyncio.sleep(0)
        assert not followup.done()
        release.set()
        assert await followup != threading.get_ident()
        assert not queued.is_set()
    finally:
        release.set()
        await asyncio.gather(*active, return_exceptions=True)
        module["_LONG_TIME_THREAD_POOL_EXECUTOR"].shutdown()


@pytest.mark.parametrize("configured", ["0", "-1", "two"])
def test_invalid_limit_fails_at_startup(monkeypatch: pytest.MonkeyPatch, configured: str) -> None:
    monkeypatch.setenv("LONG_TIME_THREAD_POOL_WORKERS", configured)
    with pytest.raises(ValueError):
        runpy.run_path(misc_utils.__file__)
