"""How many sockets a data plane process may hold, and what happens to a caller beyond that.

On Windows the process runs on asyncio's selector event loop, because
psycopg's async driver needs ``add_reader``. That loop waits with
``select()``, which CPython builds for at most 512 sockets on Windows; one
socket more raises inside the loop and ends the process. Every socket the
process keeps open on the loop therefore has a share of that number:

- caller connections, bounded here by ``ConnectionGate``;
- upstream connections, at most one per call under way, plus the health
  checks and a few idle ones kept alive;
- the Redis pool;
- database connections, which are on the loop only while a query waits, and a
  call that waits for the database is not waiting for its upstream.

Elsewhere the loop has no such limit and nothing here applies, unless
``model_gateway.max_connections`` asks for a limit on caller connections.
"""

import asyncio
import json
import logging
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from api.model_gateway import errors

logger = logging.getLogger(__name__)

# FD_SETSIZE of CPython's select module on Windows (Modules/selectmodule.c).
SELECT_LIMIT = 512
WINDOWS_MAX_CONNECTIONS = 200
# Upstream connections beyond one per caller: a round of health checks (8 at once) and idle ones kept for reuse.
_UPSTREAM_SPARE = 16
_UPSTREAM_KEEPALIVE = 16
_REDIS_CONNECTIONS = 16

# A refused caller keeps its socket this long after the answer, off the event loop, so that the answer arrives
# before the close: closing while the caller's request is still coming in resets the connection on Windows.
_LINGER_SECONDS = 1.0
# Sockets kept that way at once. They cost a handle each, not a place on the loop; a flood beyond this is cut off unanswered.
_MAX_LINGERING = 512
_WARNING_INTERVAL_SECONDS = 10.0
# How long a WebSocket may take to close after its session ended. The server itself waits 10 seconds for the caller's close frame.
_FAREWELL_SECONDS = 15.0


@dataclass(frozen=True, slots=True)
class Capacity:
    """The sockets each part of the process may hold open; ``None`` leaves a pool as it is built by default."""

    connections: int
    upstream_connections: int | None = None
    upstream_keepalive: int | None = None
    redis_connections: int | None = None

    @property
    def sockets(self) -> int:
        """The most sockets these parts can have on the event loop at once."""
        return self.connections + (self.upstream_connections or 0) + (self.redis_connections or 0)


def capacity(max_connections: int, platform: str | None = None) -> Capacity | None:
    """What ``model_gateway.max_connections`` means on this platform; ``None`` when nothing is limited."""
    if (platform or sys.platform) != "win32":
        return Capacity(connections=max_connections) if max_connections > 0 else None
    # A larger number cannot be kept: the sockets would not fit one select() call.
    connections = min(max_connections or WINDOWS_MAX_CONNECTIONS, WINDOWS_MAX_CONNECTIONS)
    return Capacity(connections=connections, upstream_connections=connections + _UPSTREAM_SPARE, upstream_keepalive=_UPSTREAM_KEEPALIVE, redis_connections=_REDIS_CONNECTIONS)


def refusal(limit: int) -> bytes:
    """The whole HTTP answer to a caller the process has no room for."""
    error = errors.gateway_overloaded(limit)
    body = json.dumps(error.body()).encode()
    head = [b"HTTP/1.1 503 Service Unavailable", b"content-type: application/json", b"content-length: %d" % len(body), b"connection: close"]
    head += [f"{name}: {value}".encode("latin-1") for name, value in error.headers.items()]
    return b"\r\n".join(head) + b"\r\n\r\n" + body


class ConnectionGate:
    """Counts the caller connections that are open and turns away the ones that do not fit."""

    def __init__(self, limit: int, *, monotonic: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self.open = 0
        self.refused = 0
        self._refusal = refusal(limit)
        self._lingering = 0
        self._monotonic = monotonic
        self._warned_at = float("-inf")
        self._refused_at_warning = 0

    def enter(self) -> bool:
        """Take a place for one connection; ``False`` when all are taken."""
        if self.open >= self.limit:
            return False
        self.open += 1
        return True

    def leave(self) -> None:
        self.open -= 1

    def turn_away(self, transport: asyncio.Transport) -> None:
        """Answer 503 and close, without the socket ever waiting on the event loop."""
        self.refused += 1
        self._warn()
        # Its place on the loop is exactly what there is no room for.
        transport.pause_reading()
        if self._lingering >= _MAX_LINGERING:
            transport.abort()
            return
        transport.write(self._refusal)
        if transport.get_write_buffer_size() > 0:
            # The answer did not go out at once; waiting until it does would put the socket on the loop.
            transport.abort()
            return
        if transport.can_write_eof():
            transport.write_eof()
        self._lingering += 1
        asyncio.get_running_loop().call_later(_LINGER_SECONDS, self._drop, transport)

    def _drop(self, transport: asyncio.Transport) -> None:
        self._lingering -= 1
        transport.abort()

    def _warn(self) -> None:
        now = self._monotonic()
        if now - self._warned_at < _WARNING_INTERVAL_SECONDS:
            return
        logger.warning(
            "model gateway: at the limit of %s caller connections; %s refused with 503 since the last notice (model_gateway.max_connections)", self.limit, self.refused - self._refused_at_warning
        )
        self._warned_at, self._refused_at_warning = now, self.refused


def counted(protocol: Callable[..., asyncio.Protocol], gate: ConnectionGate) -> type[asyncio.Protocol]:
    """A WebSocket protocol whose connections give their place at ``gate`` back when they end.

    A connection is let in as HTTP (``gated``). When it becomes a WebSocket the server puts this protocol in the
    place of that one, so from then on only this one is told that the connection is gone.

    A session has a socket to its service too, which outlives the caller while the last of it is accounted for. The
    place is therefore given back when the connection is gone *and* the session has ended.
    """
    assert isinstance(protocol, type)

    class Counted(protocol):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._line: asyncio.Transport | None = None
            self._in_session = False
            self._cut: asyncio.TimerHandle | None = None

        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            self._line = cast(asyncio.Transport, transport)
            super().connection_made(transport)

        def connection_lost(self, exc: Exception | None) -> None:
            self._line = None
            if self._cut is not None:
                self._cut.cancel()
            if not self._in_session:
                gate.leave()
            super().connection_lost(exc)

        async def run_asgi(self) -> None:
            self._in_session = True
            try:
                await super().run_asgi()
            finally:
                self._in_session = False
                if self._line is None:
                    gate.leave()
                else:
                    # The server closes a connection once everything written has gone out, which a caller that reads
                    # nothing can put off for ever.
                    self._cut = asyncio.get_running_loop().call_later(_FAREWELL_SECONDS, self._line.abort)

    return Counted


def gated(protocol: Callable[..., asyncio.Protocol], gate: ConnectionGate) -> type[asyncio.Protocol]:
    """A server protocol that hands a connection to ``protocol`` only when ``gate`` has a place for it.

    The class takes whatever the server passes to its protocol and builds
    ``protocol`` with it once the connection is admitted.
    """

    class Gated(asyncio.Protocol):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._arguments = (args, kwargs)
            self._admitted: asyncio.Protocol | None = None

        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            if not gate.enter():
                gate.turn_away(cast(asyncio.Transport, transport))
                return
            args, kwargs = self._arguments
            self._admitted = protocol(*args, **kwargs)
            self._admitted.connection_made(transport)

        def connection_lost(self, exc: Exception | None) -> None:
            if self._admitted is not None:
                gate.leave()
                self._admitted.connection_lost(exc)

        def data_received(self, data: bytes) -> None:
            if self._admitted is not None:
                self._admitted.data_received(data)

        def eof_received(self) -> bool | None:
            return self._admitted.eof_received() if self._admitted is not None else None

        def pause_writing(self) -> None:
            if self._admitted is not None:
                self._admitted.pause_writing()

        def resume_writing(self) -> None:
            if self._admitted is not None:
                self._admitted.resume_writing()

    return Gated
