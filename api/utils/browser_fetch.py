"""Per-process browser capacity shared by worker threads and async uploads."""

import asyncio
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager

from common.app_config import get_app_config

_limits = get_app_config().browser_fetch
_slots = threading.BoundedSemaphore(_limits.concurrency)


class BrowserFetchError(RuntimeError):
    """Browser capacity and deadline errors safe to return to the caller."""


class BrowserFetchBusy(BrowserFetchError):
    def __init__(self) -> None:
        super().__init__("Too many concurrent browser fetch requests. Please try again later.")


@contextmanager
def browser_fetch_slot() -> Iterator[float]:
    """Hold the permit through WebDriver shutdown, including failed starts."""
    if not _slots.acquire(timeout=_limits.acquire_timeout):
        raise BrowserFetchBusy()
    try:
        yield _limits.timeout
    finally:
        _slots.release()


@asynccontextmanager
async def async_browser_fetch_slot() -> AsyncIterator[None]:
    # A blocking acquire in a worker can outlive a cancelled coroutine and take
    # a permit with nobody left to release it. Only acquire on the event loop.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _limits.acquire_timeout
    while not _slots.acquire(blocking=False):
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise BrowserFetchBusy()
        await asyncio.sleep(min(remaining, 0.05))

    try:
        async with asyncio.timeout(_limits.timeout):
            yield
    except TimeoutError as exc:
        raise BrowserFetchError("Browser fetch timed out. Please try again later.") from exc
    finally:
        _slots.release()
