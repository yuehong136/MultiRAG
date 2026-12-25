"""A port in front of one MCP server that loses requests or answers where a test wants."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from collections import defaultdict
from collections.abc import Coroutine, Iterator
from contextlib import contextmanager
from typing import Any, Literal
from urllib.parse import urlsplit

# "lost" before the server sees the request, "dropped" before and "unanswered" after it
# has answered, "held" until ``release``, and three digits instead of its answer.
# "refusing" is held as well, and then answered with 403 in place of the server.
Fault = Literal["lost", "dropped", "unanswered", "held", "refusing", "401", "403", "404", "503"]


class Wire:
    def __init__(self, url: str) -> None:
        self._back = urlsplit(url).port
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True).start()
        self._writers: set[asyncio.StreamWriter] = set()
        self._faults: defaultdict[str, list[Fault]] = defaultdict(list)
        self._released = asyncio.Event()
        # Every action that has left a worker, in order. A lookup is none.
        self.left: list[dict[str, Any]] = []
        self.port = 0
        self.up()
        self.url = f"http://127.0.0.1:{self.port}/mcp"

    def _run(self, step: Coroutine[Any, Any, None]) -> None:
        asyncio.run_coroutine_threadsafe(step, self._loop).result(10)

    def up(self) -> None:
        async def listen() -> None:
            self._listener = await asyncio.start_server(self._serve, "127.0.0.1", self.port)
            self.port = self._listener.sockets[0].getsockname()[1]

        self._run(listen())

    def down(self) -> None:
        """Nobody listens any more, and every connection has ended."""

        async def leave() -> None:
            self._listener.close()
            for writer in list(self._writers):
                writer.close()
            await asyncio.sleep(0.05)

        self._run(leave())

    def close(self) -> None:
        self.down()
        self._loop.call_soon_threadsafe(self._loop.stop)

    def fail(self, key: str, *faults: Fault) -> None:
        """What happens to the next actions with this key. After that they pass."""
        self._faults[key] += faults

    def release(self) -> None:
        """Let go of the answers that are held right now."""

        async def let_go() -> None:
            self._released.set()
            self._released.clear()

        self._run(let_go())

    def sent(self, key: str) -> int:
        return sum(record["key"] == key for record in self.left)

    async def arrived(self, key: str, times: int = 1) -> None:
        """Wait until an action with this key has left its worker."""
        for _ in range(1500):
            if self.sent(key) >= times:
                return
            await asyncio.sleep(0.02)
        raise AssertionError("The action was not sent")

    def _fault(self, body: bytes) -> Fault | None:
        if b'"tools/call"' not in body:
            return None
        params = json.loads(body)["params"]
        given = params.get("arguments") or {}
        key = given.get("order") or given.get("request")
        if key is not None and params["name"] == "status":
            # A lookup does not count as sent. "status:<key>" says what happens to it.
            faults = self._faults["status:" + key]
            return faults.pop(0) if faults else None
        if key is None:
            return None
        self.left.append({"tool": params["name"], "key": key, "arguments": given})
        # A key that does not exist yet can only be known by its tool.
        faults = self._faults[key] or self._faults[params["name"]]
        return faults.pop(0) if faults else None

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        with contextlib.suppress(asyncio.IncompleteReadError, OSError):
            while await self._exchange(reader, writer):
                pass
        self._writers.discard(writer)
        writer.close()

    async def _exchange(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bool:
        """Pass on one request and its answer. False if the connection has to end."""
        head = await reader.readuntil(b"\r\n\r\n")
        body = await reader.readexactly(_length(head))
        fault = self._fault(body)
        if fault == "lost":
            return False
        if fault == "refusing":
            await self._released.wait()
            fault = "403"
        if fault is not None and fault.isdigit():
            writer.write(f"HTTP/1.1 {fault} Controlled\r\ncontent-length: 0\r\n\r\n".encode())
            await writer.drain()
            return True
        back, forward = await asyncio.open_connection("127.0.0.1", self._back)
        try:
            forward.write(head.replace(str(self.port).encode(), str(self._back).encode()) + body)
            await forward.drain()
            if fault == "dropped":
                # The server has the whole request before it notices anything.
                await asyncio.sleep(0.3)
                return False
            answer = await back.readuntil(b"\r\n\r\n")
            if fault == "unanswered":
                # Until the server has said everything, so that it has also done everything.
                await _rest(back, answer, None)
                return False
            if fault == "held":
                await self._released.wait()
            writer.write(answer)
            await _rest(back, answer, writer)
            return True
        finally:
            forward.close()


def _length(head: bytes) -> int:
    return next((int(line.split(b":")[1]) for line in head.lower().split(b"\r\n") if line.startswith(b"content-length:")), 0)


async def _rest(back: asyncio.StreamReader, head: bytes, writer: asyncio.StreamWriter | None) -> None:
    if b"content-length:" in head.lower():
        rest = await back.readexactly(_length(head))
        if writer is not None:
            writer.write(rest)
            await writer.drain()
        return
    while chunk := await back.read(65536):
        if writer is not None:
            writer.write(chunk)
            await writer.drain()
        if chunk.endswith(b"0\r\n\r\n"):
            break


@contextmanager
def wire(url: str) -> Iterator[Wire]:
    value = Wire(url)
    try:
        yield value
    finally:
        value.close()
