"""The limit on caller connections: what it is on each platform, and what a caller beyond it gets."""

import asyncio
import json
import re
import socket
import sys
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager

import pytest
from fastapi import FastAPI, WebSocket
from websockets.sync.client import connect

from api.model_gateway import overload, server
from api.model_gateway.overload import Capacity, ConnectionGate, capacity, gated
from common.app_config import ModelGatewayConfig
from tests.support.event_loop import UVICORN_LOOP
from tests.support.served import served

# What the process needs besides the sockets the capacity counts: the listening socket, the loop's own wake-up
# socket, database connections of calls that are being logged, and room for a mistake in this arithmetic.
_OTHER_SOCKETS = 64


def test_nothing_is_limited_off_windows_unless_asked():
    assert capacity(0, "linux") is None
    # A limit somebody asks for bounds the callers only; the pools stay as they are.
    assert capacity(300, "linux") == Capacity(connections=300)


@pytest.mark.parametrize("configured", [0, 50, 200, 5000])
def test_on_windows_every_socket_fits_one_select_call(configured):
    room = capacity(configured, "win32")

    assert room is not None
    assert room.connections == (min(configured, 200) if configured else 200)
    # Every caller may have a call under way, and the health checks run beside them.
    assert room.upstream_connections is not None and room.upstream_connections >= room.connections + 8
    assert room.redis_connections is not None and room.upstream_keepalive is not None
    assert room.sockets + room.upstream_keepalive + _OTHER_SOCKETS <= overload.SELECT_LIMIT


def test_the_refusal_is_a_complete_answer_in_the_error_envelope():
    head, _, body = overload.refusal(200).partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")

    assert lines[0] == b"HTTP/1.1 503 Service Unavailable"
    assert {b"content-type: application/json", b"connection: close", b"retry-after: 1", b"content-length: %d" % len(body)} <= set(lines)
    assert json.loads(body)["error"] == {"message": "The gateway is at its limit of 200 connections. Try again shortly.", "type": "server_error", "param": None, "code": "gateway_overloaded"}


class _Echo(asyncio.Protocol):
    """Stands for the server's own protocol: it answers what it is sent."""

    made = 0

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        type(self).made += 1
        self.transport = transport

    def data_received(self, data: bytes) -> None:
        self.transport.write(data)  # type: ignore[attr-defined]


async def _echoed(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, data: bytes) -> bytes:
    writer.write(data)
    await writer.drain()
    return await asyncio.wait_for(reader.readexactly(len(data)), 5)


async def test_a_connection_beyond_the_limit_is_answered_503_and_never_reaches_the_server(monkeypatch):
    class Served(_Echo):
        made = 0

    monkeypatch.setattr(overload, "_LINGER_SECONDS", 0.2)
    gate = ConnectionGate(2)
    listener = await asyncio.get_running_loop().create_server(gated(Served, gate), "127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    try:
        first = await asyncio.open_connection("127.0.0.1", port)
        second = await asyncio.open_connection("127.0.0.1", port)
        assert await _echoed(*first, b"one") == b"one" and await _echoed(*second, b"two") == b"two"

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        # The caller sends its request as usual; the answer was already on its way and the connection ends after it.
        writer.write(b"POST /v1/chat/completions HTTP/1.1\r\nhost: gateway\r\ncontent-length: 2\r\n\r\n{}")
        answer = await asyncio.wait_for(reader.read(-1), 5)
        writer.close()

        assert answer == overload.refusal(2)
        assert (gate.open, gate.refused, Served.made) == (2, 1, 2)

        # A place that is given back can be taken again.
        first[1].close()
        await first[1].wait_closed()
        for _ in range(100):
            if gate.open == 1:
                break
            await asyncio.sleep(0.01)
        third = await asyncio.open_connection("127.0.0.1", port)
        assert await _echoed(*third, b"three") == b"three"
        assert (gate.open, gate.refused, Served.made) == (2, 1, 3)
        for _reader, open_writer in (second, third):
            open_writer.close()
        # The refused socket is dropped once its answer had time to arrive.
        await asyncio.sleep(0.3)
    finally:
        listener.close()
        await listener.wait_closed()


class _Transport(asyncio.Transport):
    """Records what the gate does with a refused connection."""

    def __init__(self, *, unsent: int = 0) -> None:
        super().__init__()
        self.did: list[str] = []
        self._unsent = unsent

    def pause_reading(self) -> None:
        self.did.append("pause")

    def write(self, data: bytes | bytearray | memoryview) -> None:
        self.did.append("write")

    def get_write_buffer_size(self) -> int:
        return self._unsent

    def can_write_eof(self) -> bool:
        return True

    def write_eof(self) -> None:
        self.did.append("eof")

    def abort(self) -> None:
        self.did.append("abort")


async def test_a_refused_socket_is_taken_off_the_loop_before_anything_else_and_dropped_after_the_answer(monkeypatch):
    monkeypatch.setattr(overload, "_LINGER_SECONDS", 0.01)
    gate, transport = ConnectionGate(0), _Transport()

    gate.turn_away(transport)

    # Reading is paused first: a socket that waits for input would hold one of the places the limit protects.
    assert transport.did == ["pause", "write", "eof"]
    await asyncio.sleep(0.05)
    assert transport.did == ["pause", "write", "eof", "abort"]


async def test_a_refused_socket_that_cannot_take_the_answer_at_once_is_dropped_without_waiting():
    gate, transport = ConnectionGate(0), _Transport(unsent=120)

    gate.turn_away(transport)

    assert transport.did == ["pause", "write", "abort"]


async def test_only_so_many_refused_sockets_are_kept_for_their_answer(monkeypatch):
    monkeypatch.setattr(overload, "_MAX_LINGERING", 2)
    gate = ConnectionGate(0)
    transports = [_Transport() for _ in range(3)]

    for transport in transports:
        gate.turn_away(transport)

    assert [transport.did for transport in transports] == [["pause", "write", "eof"], ["pause", "write", "eof"], ["pause", "abort"]]
    assert gate.refused == 3


def test_a_flood_of_refusals_is_one_log_line_per_interval(caplog):
    clock = [0.0]
    gate = ConnectionGate(1, monotonic=lambda: clock[0])

    with caplog.at_level("WARNING", logger="api.model_gateway.overload"):
        for _ in range(5):
            gate.refused += 1
            gate._warn()
        clock[0] = 11.0
        gate.refused += 1
        gate._warn()

    # The message, not record.args: the application's masking filter formats a record and empties its args.
    notices = [re.search(r"limit of (\d+) caller connections; (\d+) refused", record.getMessage()) for record in caplog.records]
    assert [notice and notice.groups() for notice in notices] == [("1", "1"), ("1", "5")]


def test_the_server_gets_the_gate_wherever_a_limit_applies():
    limited = server.server_options(ModelGatewayConfig(enabled=True, http_port=9391, max_connections=3))
    default = server.server_options(ModelGatewayConfig(enabled=True, http_port=9391))

    assert (limited["port"], limited["loop"]) == (9391, UVICORN_LOOP)
    assert issubclass(limited["http"], asyncio.Protocol) and issubclass(limited["ws"], asyncio.Protocol)
    # Without a configured limit only Windows has one; elsewhere uvicorn runs as it always did.
    assert ("http" in default) == ("ws" in default) == (sys.platform == "win32")
    assert default["loop"] == UVICORN_LOOP


@contextmanager
def _served(max_connections: int) -> Iterator[int]:
    """A small application behind the data plane's own server options; yields its port."""
    app = FastAPI()

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.websocket("/echo")
    async def echo(websocket: WebSocket) -> None:
        await websocket.accept()
        while True:
            await websocket.send_text(await websocket.receive_text())

    with served(app, ModelGatewayConfig(enabled=True, http_port=0, max_connections=max_connections)) as port:
        yield port


def _get(connection: socket.socket) -> bytes:
    """One request on a connection that stays open afterwards; the answer up to the end of its body."""
    connection.sendall(b"GET /healthz HTTP/1.1\r\nhost: gateway\r\n\r\n")
    answer = b""
    while b'{"status":"ok"}' not in answer:
        chunk = connection.recv(4096)
        if not chunk:
            break
        answer += chunk
    return answer


_UPGRADE = b"GET /echo HTTP/1.1\r\nhost: gateway\r\nconnection: Upgrade\r\nupgrade: websocket\r\nsec-websocket-version: 13\r\nsec-websocket-key: AAAAAAAAAAAAAAAAAAAAAA==\r\n\r\n"


def _until_closed(connection: socket.socket) -> bytes:
    answer = b""
    while chunk := connection.recv(4096):
        answer += chunk
    return answer


def test_uvicorn_serves_callers_up_to_the_limit_and_refuses_the_next_one():
    with _served(2) as port:
        with closing(socket.create_connection(("127.0.0.1", port), timeout=10)) as first, closing(socket.create_connection(("127.0.0.1", port), timeout=10)) as second:
            assert _get(first).startswith(b"HTTP/1.1 200") and _get(second).startswith(b"HTTP/1.1 200")

            with closing(socket.create_connection(("127.0.0.1", port), timeout=10)) as third:
                third.sendall(b"GET /healthz HTTP/1.1\r\nhost: gateway\r\n\r\n")
                refused = _until_closed(third)
            assert refused.startswith(b"HTTP/1.1 503") and json.loads(refused.partition(b"\r\n\r\n")[2])["error"]["code"] == "gateway_overloaded"

            # The callers that were let in are served as before.
            assert _get(first).startswith(b"HTTP/1.1 200")

        # Both places are free again once their connections are gone.
        deadline = time.monotonic() + 10
        while True:
            with closing(socket.create_connection(("127.0.0.1", port), timeout=10)) as again:
                again.sendall(b"GET /healthz HTTP/1.1\r\nhost: gateway\r\nconnection: close\r\n\r\n")
                answer = _until_closed(again)
            if answer.startswith(b"HTTP/1.1 200") or time.monotonic() > deadline:
                break
            time.sleep(0.05)
        assert answer.startswith(b"HTTP/1.1 200")


def test_a_websocket_keeps_its_place_until_it_ends():
    """The server changes a connection's protocol when it becomes a WebSocket; the gate must still hear of its end."""
    with _served(1) as port:
        for _ in range(3):
            with connect(f"ws://127.0.0.1:{port}/echo", open_timeout=10) as live:
                live.send("hello")
                assert live.recv(timeout=10) == "hello"
                # The only place is taken, by a connection that is no longer HTTP.
                # The gate answers before it reads, which the WebSocket client cannot take, so both callers are plain sockets.
                for request in (b"GET /healthz HTTP/1.1\r\nhost: gateway\r\n\r\n", _UPGRADE):
                    with closing(socket.create_connection(("127.0.0.1", port), timeout=10)) as other:
                        other.sendall(request)
                        assert _until_closed(other).startswith(b"HTTP/1.1 503")
            deadline = time.monotonic() + 10
            while True:
                with closing(socket.create_connection(("127.0.0.1", port), timeout=10)) as again:
                    again.sendall(b"GET /healthz HTTP/1.1\r\nhost: gateway\r\nconnection: close\r\n\r\n")
                    answer = _until_closed(again)
                if answer.startswith(b"HTTP/1.1 200") or time.monotonic() > deadline:
                    break
                time.sleep(0.05)
            assert answer.startswith(b"HTTP/1.1 200")
            time.sleep(0.1)
