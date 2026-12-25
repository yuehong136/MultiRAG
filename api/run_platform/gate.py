"""Hold one tool call back until a transaction has said that it may leave."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from common.exceptions import ToolError
from common.mcp_tool_call_conn import Departure

# A process can be frozen right behind any check, so this only narrows the gap.
SEND_WITHIN = timedelta(seconds=10)


class Gate:
    """Lets one call of one tool leave, once ``allow`` has committed that it may. The call waits on the loop of its session."""

    def __init__(self, tool: str, allow: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]) -> None:
        self.seen: Departure | None = None
        self.failure: Exception | None = None
        self._tool = tool
        self._allow = allow
        self._loop = asyncio.get_running_loop()
        self._lock = threading.Lock()
        self._used = False
        self._shut = False

    def shut(self) -> None:
        """Nobody waits for this call any more."""
        with self._lock:
            self._used = self._shut = True

    async def _decide(self, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self._allow(arguments)
        except Exception as error:
            self.failure = error
            raise

    async def open(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._used or name != self._tool:
                raise ToolError("This call may not leave", code="not_sent")
            self._used = True
        started = time.monotonic()
        allowed = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(self._decide(arguments), self._loop))
        if self._shut or time.monotonic() - started > SEND_WITHIN.total_seconds():
            raise ToolError("This call may no longer leave", code="not_sent")
        return allowed

    def closed(self, seen: Departure) -> None:
        self.seen = seen
