"""Cooperative shutdown on process signals for standalone asyncio workers.

Modelled on Uvicorn's ``Server.capture_signals``: handlers are installed with
``signal.signal`` on every platform, because Windows event loops do not
implement ``loop.add_signal_handler``, and the previous handlers come back
when the block ends.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import FrameType
from typing import Any

logger = logging.getLogger(__name__)

# Ctrl+C, `kill <pid>` or a container stop, and Ctrl+Break in a Windows console.
HANDLED_SIGNALS: tuple[signal.Signals, ...] = (signal.SIGINT, signal.SIGTERM)
if sys.platform == "win32":
    HANDLED_SIGNALS += (signal.SIGBREAK,)

_Handler = Callable[[int, FrameType | None], Any] | int | signal.Handlers | None


@contextmanager
def stop_on_signals(stop: asyncio.Event) -> Iterator[None]:
    """Set ``stop`` on the first handled signal while the block runs.

    The owner finishes its current step and checks ``stop``. A second Ctrl+C
    goes to the SIGINT handler that was installed before, so under
    ``asyncio.run`` it cancels the main task and a third raises
    ``KeyboardInterrupt``. A repeated SIGTERM does not escalate: supervisors
    follow it with their own kill after a grace period. Signals can only be
    handled in the main thread; elsewhere the block runs unchanged.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    loop = asyncio.get_running_loop()
    previous: dict[signal.Signals, _Handler] = {}
    requested = False

    def request_stop(signum: int) -> None:
        if not stop.is_set():
            logger.warning("Received %s; stopping after the current step (press Ctrl+C again to force)", signal.Signals(signum).name)
        stop.set()

    def handle(signum: int, frame: FrameType | None) -> None:
        nonlocal requested
        if requested and signum == signal.SIGINT:
            escalate = previous.get(signal.SIGINT)
            if not callable(escalate):
                raise KeyboardInterrupt
            escalate(signum, frame)
            return
        requested = True
        # This runs between bytecodes on the loop's own thread: leave asyncio
        # state to a loop callback, which also wakes a loop blocked in its poll.
        loop.call_soon_threadsafe(request_stop, signum)

    try:
        for handled in HANDLED_SIGNALS:
            previous[handled] = signal.signal(handled, handle)
        yield
    finally:
        for handled, handler in reversed(previous.items()):
            # None means a handler installed outside Python, which cannot be put back.
            signal.signal(handled, signal.SIG_DFL if handler is None else handler)
