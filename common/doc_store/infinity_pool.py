"""Limit simultaneous Infinity sessions, including connections still opening."""

from collections.abc import Callable
from concurrent.futures import CancelledError
from math import isfinite
from threading import Condition, Event
from time import monotonic
from typing import Any


class InfinityPoolTimeout(TimeoutError):
    """All Infinity sessions stayed busy until the acquisition deadline."""


class BoundedInfinityPool:
    """Give each borrower an exclusive SDK session until the last RPC returns.

    The SDK's free list only limits idle sessions. Reserve capacity before
    dialing and keep it reserved until disconnect completes. No network call
    runs under the condition lock.
    """

    def __init__(self, connect: Callable[[], Any], max_size: int) -> None:
        if max_size < 1:
            raise ValueError("Infinity pool size must be positive")
        self._connect = connect
        self._limit = max_size
        self._condition = Condition()
        self._open = 0
        self._generation = 0
        self._closed = False
        self._idle: list[Any] = []
        self._active: dict[int, tuple[Any, int]] = {}

    def _check(self, cancel: Event | None) -> None:
        if self._closed:
            raise RuntimeError("Infinity pool is closed")
        if cancel is not None and cancel.is_set():
            raise CancelledError("Infinity connection wait cancelled")

    def get_conn(self, *, timeout: float = 30, cancel: Event | None = None) -> Any:
        """Bound time waiting for capacity. SDK connect and RPCs are synchronous."""
        if not isfinite(timeout) or timeout < 0:
            raise ValueError("Infinity pool timeout must be finite and nonnegative")
        deadline = monotonic() + timeout
        with self._condition:
            self._check(cancel)
            while not self._idle and self._open >= self._limit:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise InfinityPoolTimeout("Infinity connection pool exhausted")
                self._condition.wait(remaining if cancel is None else min(remaining, 0.05))
                self._check(cancel)
            generation = self._generation
            if self._idle:
                conn = self._idle.pop()
                self._active[id(conn)] = (conn, generation)
                return conn
            self._open += 1
        try:
            conn = self._connect()
        except BaseException:
            self._free_slot()
            raise
        try:
            with self._condition:
                self._check(cancel)
                if generation != self._generation:
                    raise RuntimeError("Infinity pool refreshed while connecting")
                self._active[id(conn)] = (conn, generation)
                return conn
        except BaseException:
            self._disconnect(conn)
            raise

    def _free_slot(self) -> None:
        with self._condition:
            self._open -= 1
            self._condition.notify_all()

    def _disconnect(self, conn: Any) -> None:
        try:
            conn.disconnect()
        finally:
            self._free_slot()

    def release_conn(self, conn: Any) -> None:
        with self._condition:
            lease = self._active.pop(id(conn), None)
            if lease is None:
                raise ValueError("Infinity connection is not checked out from this pool")
            if not self._closed and lease[1] == self._generation and len(self._idle) < 2:
                self._idle.append(conn)
                self._condition.notify_all()
                return
        self._disconnect(conn)

    def _retire(self, *, close: bool) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = close
            self._generation += 1
            idle, self._idle = self._idle, []
            self._condition.notify_all()
        failures = []
        for conn in idle:
            try:
                self._disconnect(conn)
            except Exception as exc:
                failures.append(exc)
        if failures:
            raise ExceptionGroup("Infinity session cleanup failed", failures)

    def reset(self) -> None:
        """Retire unhealthy sessions without invalidating existing store handles."""
        self._retire(close=False)

    def destroy(self) -> None:
        """Reject new borrowers immediately and close active sessions on return."""
        self._retire(close=True)
