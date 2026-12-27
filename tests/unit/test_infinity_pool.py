"""Hard capacity, cancellation and lifecycle of the process-wide Infinity pool."""

from concurrent.futures import CancelledError, ThreadPoolExecutor
from threading import Event
from typing import Any
from unittest.mock import Mock

import pytest

from common.doc_store.infinity_pool import BoundedInfinityPool, InfinityPoolTimeout


def test_single_slot_exhaustion_and_hand_off() -> None:
    create = Mock(side_effect=lambda: Mock())
    pool = BoundedInfinityPool(create, 1)
    first = pool.get_conn()
    with pytest.raises(InfinityPoolTimeout):
        pool.get_conn(timeout=0)
    with pytest.raises(ValueError):
        pool.release_conn(Mock())
    started = Event()
    cancel = Event()

    def acquire() -> Any:
        started.set()
        return pool.get_conn(timeout=2, cancel=cancel)

    with ThreadPoolExecutor(max_workers=2) as workers:
        pending = workers.submit(acquire)
        assert started.wait(1)
        cancel.set()
        with pytest.raises(CancelledError):
            pending.result(1)
        next_conn = workers.submit(pool.get_conn, timeout=2)
        pool.release_conn(first)
        assert next_conn.result(1) is first
    pool.release_conn(first)
    with pytest.raises(ValueError):
        pool.release_conn(first)
    create.assert_called_once()
    pool.destroy()
    first.disconnect.assert_called_once()


@pytest.mark.parametrize("limit", [0, -1])
def test_pool_rejects_invalid_capacity(limit: int) -> None:
    with pytest.raises(ValueError):
        BoundedInfinityPool(Mock(), limit)


@pytest.mark.parametrize("timeout", [-1.0, float("inf"), float("nan")])
def test_pool_rejects_unbounded_timeouts(timeout: float) -> None:
    create = Mock()
    with pytest.raises(ValueError):
        BoundedInfinityPool(create, 1).get_conn(timeout=timeout)
    create.assert_not_called()


def test_failed_open_and_close_return_capacity() -> None:
    session = Mock()
    session.disconnect.side_effect = RuntimeError("closed")
    next_session = Mock()
    pool = BoundedInfinityPool(Mock(side_effect=[OSError("unavailable"), session, next_session]), 1)
    with pytest.raises(OSError):
        pool.get_conn()
    assert pool.get_conn(timeout=0) is session
    pool.reset()
    session.disconnect.assert_not_called()
    with pytest.raises(InfinityPoolTimeout):
        pool.get_conn(timeout=0)
    with pytest.raises(RuntimeError, match="closed"):
        pool.release_conn(session)
    assert pool.get_conn(timeout=0) is next_session
    pool.release_conn(next_session)
    pool.destroy()
    next_session.disconnect.assert_called_once()


def test_pool_reserves_opening_sessions_and_closes_late_arrivals() -> None:
    opened, resume = Event(), Event()
    session = Mock()

    def connect() -> Any:
        opened.set()
        assert resume.wait(3)
        return session

    pool = BoundedInfinityPool(connect, 1)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(pool.get_conn)
        assert opened.wait(1)
        with pytest.raises(InfinityPoolTimeout):
            pool.get_conn(timeout=0)
        waiting = workers.submit(pool.get_conn, timeout=2)
        pool.destroy()
        with pytest.raises(RuntimeError, match="closed"):
            waiting.result(1)
        resume.set()
        with pytest.raises(RuntimeError, match="closed"):
            first.result(1)
    session.disconnect.assert_called_once()


def test_pool_limits_idle_and_drains_in_use_sessions() -> None:
    pool = BoundedInfinityPool(lambda: Mock(), 4)
    sessions = [pool.get_conn() for _ in range(4)]
    for conn in sessions[:3]:
        pool.release_conn(conn)
    sessions[2].disconnect.assert_called_once()
    for conn in sessions[:2]:
        conn.disconnect.assert_not_called()
    pool.destroy()
    pool.destroy()
    with pytest.raises(RuntimeError, match="closed"):
        pool.get_conn()
    sessions[3].disconnect.assert_not_called()
    pool.release_conn(sessions[3])
    for conn in sessions:
        conn.disconnect.assert_called_once()
