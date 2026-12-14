"""Signal-driven cooperative stop for standalone asyncio workers, with real signals."""

import asyncio
import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from types import FrameType

import pytest

from common.shutdown_signals import HANDLED_SIGNALS, stop_on_signals


@contextmanager
def recorded_previous_handlers() -> Iterator[list[int]]:
    """Make recorders the handlers in place before the block; a missed handler can then never interrupt the test run."""
    received: list[int] = []

    def record(signum: int, _frame: FrameType | None) -> None:
        received.append(signum)

    originals = {handled: signal.signal(handled, record) for handled in HANDLED_SIGNALS}
    try:
        yield received
    finally:
        for handled, handler in originals.items():
            signal.signal(handled, handler)


def current_handlers() -> dict[signal.Signals, object]:
    return {handled: signal.getsignal(handled) for handled in HANDLED_SIGNALS}


def test_handled_signals_cover_ctrl_c_termination_and_windows_ctrl_break() -> None:
    expected = {signal.SIGINT, signal.SIGTERM}
    if hasattr(signal, "SIGBREAK"):
        expected.add(signal.SIGBREAK)
    assert set(HANDLED_SIGNALS) == expected


@pytest.mark.parametrize("handled", HANDLED_SIGNALS, ids=lambda handled: handled.name)
async def test_first_signal_requests_stop_and_the_previous_handlers_come_back(handled: signal.Signals) -> None:
    with recorded_previous_handlers() as received:
        installed = current_handlers()
        stop = asyncio.Event()
        with stop_on_signals(stop):
            assert current_handlers() != installed
            signal.raise_signal(handled)
            await asyncio.wait_for(stop.wait(), timeout=5)
        assert received == []
        assert current_handlers() == installed


async def test_second_ctrl_c_goes_to_the_previous_handler() -> None:
    with recorded_previous_handlers() as received:
        stop = asyncio.Event()
        with stop_on_signals(stop):
            signal.raise_signal(signal.SIGINT)
            await asyncio.wait_for(stop.wait(), timeout=5)
            assert received == []
            signal.raise_signal(signal.SIGINT)
            assert received == [signal.SIGINT]


async def test_repeated_termination_signal_does_not_escalate() -> None:
    with recorded_previous_handlers() as received:
        stop = asyncio.Event()
        with stop_on_signals(stop):
            signal.raise_signal(signal.SIGTERM)
            signal.raise_signal(signal.SIGTERM)
            await asyncio.wait_for(stop.wait(), timeout=5)
        assert received == []


def test_second_ctrl_c_under_asyncio_run_cancels_the_main_task_after_its_cleanup() -> None:
    events: list[str] = []

    async def main() -> None:
        stop = asyncio.Event()
        with stop_on_signals(stop):
            try:
                signal.raise_signal(signal.SIGINT)
                await asyncio.wait_for(stop.wait(), timeout=5)
                events.append("stop requested")
                signal.raise_signal(signal.SIGINT)
                await asyncio.sleep(5)
                events.append("not cancelled")
            finally:
                events.append("cleanup")

    # asyncio.run installs its own SIGINT handler only over the default one.
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with pytest.raises(KeyboardInterrupt):
            asyncio.run(main())
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        signal.signal(signal.SIGINT, previous)
    assert events == ["stop requested", "cleanup"]


def test_outside_the_main_thread_the_block_runs_without_handlers() -> None:
    before = current_handlers()
    outcome: list[object] = []

    async def body() -> None:
        with stop_on_signals(asyncio.Event()):
            outcome.append(current_handlers())

    def run() -> None:
        try:
            asyncio.run(body())
        except BaseException as error:
            outcome.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert outcome == [before]
