"""A model provider and MCP servers in a process of their own, which no failure of a worker reaches.

They write down what arrives before they answer. The model follows a plan that
the question itself carries, so that no state has to be shared with a test::

    {"plan": [[["look", {"n": "$ask"}]]], "say": "done"}

Every inner list is one reply with its tool calls. ``$ask`` becomes the number
of the request, so a model that is asked again asks for something else. Text in
place of the arguments is sent as it is, however broken.

The bank writes down what it received and what it did. How it behaves is part of
the document number: "refused-" is turned down, "mute-" gets no number back,
"slow-" is carried out two seconds after its request, whoever still listens,
"late-" is found by the third lookup and "hidden-" by none.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SERVERS = ("mcp-a", "mcp-b", "bank")


def question(*plan: list[tuple[str, dict[str, Any] | str]], say: str = "done") -> str:
    return json.dumps({"plan": plan, "say": say})


def planned(number: int, messages: list[dict[str, Any]]) -> dict[str, Any]:
    """The reply to this request, given what it contains."""
    # A draft keeps its conversation, so earlier questions may come first.
    asked = max(at for at, message in enumerate(messages) if message["role"] == "user")
    script = json.loads(messages[asked]["content"])
    at = sum(message["role"] == "assistant" for message in messages[asked:])
    if at >= len(script["plan"]):
        return {"role": "assistant", "content": script["say"]}
    calls = [
        {"id": f"call-{at}-{number}-{slot}", "type": "function", "function": {"name": name, "arguments": args if isinstance(args, str) else json.dumps(_filled(args, number))}}
        for slot, (name, args) in enumerate(script["plan"][at])
    ]
    return {"role": "assistant", "content": None, "tool_calls": calls}


def _note(folder: Path, file: str, record: dict[str, Any]) -> None:
    with (folder / file).open("a", encoding="utf-8") as out:
        out.write(json.dumps(record) + "\n")


def _filled(value: Any, number: int) -> Any:
    if isinstance(value, dict):
        return {key: _filled(item, number) for key, item in value.items()}
    return number if value == "$ask" else value


def _application(folder: Path) -> Any:
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    asked = 0

    async def model(request: Request) -> Response:
        nonlocal asked
        asked += 1
        number = asked
        body = await request.json()
        messages = body["messages"]
        _note(folder, "asked", {"number": number, "results": [message["content"] for message in messages if message["role"] == "tool"]})
        reply = planned(number, messages)
        head = {"id": "outside", "created": 1, "model": "test-model"}
        choice = {"index": 0, "finish_reason": "tool_calls" if reply.get("tool_calls") else "stop"}
        if body.get("stream"):
            delta = reply | {"tool_calls": [call | {"index": at} for at, call in enumerate(reply["tool_calls"])]} if reply.get("tool_calls") else reply
            chunk = json.dumps(head | {"object": "chat.completion.chunk", "choices": [choice | {"delta": delta}]})
            return Response(f"data: {chunk}\n\ndata: [DONE]\n\n", media_type="text/event-stream")
        return JSONResponse(head | {"object": "chat.completion", "choices": [choice | {"message": reply}]})

    return Starlette(routes=[Route("/v1/chat/completions", model, methods=["POST"])])


def _server(folder: Path, name: str) -> Any:
    from mcp.server import MCPServer

    server = MCPServer(name, version="1")

    @server.tool()
    async def look(n: int = 0) -> str:
        _note(folder, "received", {"server": name, "tool": "look", "n": n})
        return f"looked at {n}"

    @server.tool()
    async def find(n: int = 0) -> str:
        _note(folder, "received", {"server": name, "tool": "find", "n": n})
        return f"found {n}"

    return server


def _bank(folder: Path) -> Any:
    from mcp.server import MCPServer

    server = MCPServer("bank", version="1")
    done: dict[str, str] = {}
    looked = Counter[str]()
    effects = 0
    running = set[asyncio.Task[Any]]()
    busy = set[str]()
    underway: dict[str, asyncio.Task[Any]] = {}

    def carry_out(tool: str, key: str, given: dict[str, Any]) -> dict[str, Any]:
        nonlocal effects
        effects += 1
        done.setdefault(key, f"P-{effects}")
        _note(folder, "effects", {"tool": tool, "key": key, "number": f"P-{effects}"} | given)
        return {"state": "accepted"} if key.startswith("mute-") else {"number": f"P-{effects}"}

    async def act(tool: str, key: str, given: dict[str, Any], *, once: bool = False) -> dict[str, Any]:
        _note(folder, "received", {"server": "bank", "tool": tool, "key": key} | given)
        if key.startswith("refused-") or key in busy:
            return {"code": "limit_exceeded"}
        if once and key in done:
            return {"number": done[key]}
        if once and key in underway:
            # The promise also holds for a request that arrives before the first one is done.
            return await asyncio.shield(underway[key])
        if not key.startswith(("slow-", "busy-")):
            return carry_out(tool, key, given)
        if key.startswith("busy-"):
            # The first request holds the limit, so another one is refused while it is carried out.
            busy.add(key)

        async def later() -> dict[str, Any]:
            await asyncio.sleep(2)
            busy.discard(key)
            underway.pop(key, None)
            return carry_out(tool, key, given)

        task = asyncio.create_task(later())
        running.add(task)
        task.add_done_callback(running.discard)
        if once:
            underway[key] = task
        return await asyncio.shield(task)

    @server.tool()
    async def pay(order: str, amount: int = 0) -> dict[str, Any]:
        return await act("pay", order, {"amount": amount})

    @server.tool()
    async def settle(order: str, amount: int = 0) -> dict[str, Any]:
        """The same order is settled only once."""
        return await act("settle", order, {"amount": amount}, once=True)

    @server.tool()
    async def note(text: str, request: str = "") -> dict[str, Any]:
        return await act("note", request, {"text": text})

    @server.tool()
    async def status(order: str = "", request: str = "") -> dict[str, Any]:
        key = order or request
        _note(folder, "looked", {"key": key})
        looked[key] += 1
        found = key in done and not key.startswith("hidden-") and (not key.startswith("late-") or looked[key] >= 3)
        return {"number": done[key]} if found else {"code": "unknown_order"}

    return server


async def _serve(folder: Path, ports: list[int]) -> None:
    import uvicorn

    applications = [_application(folder), *((_bank(folder) if name == "bank" else _server(folder, name)).streamable_http_app() for name in SERVERS)]
    servers = [uvicorn.Server(uvicorn.Config(application, host="127.0.0.1", port=port, log_level="warning")) for application, port in zip(applications, ports, strict=True)]
    for server in servers:
        # Only one of them could own the signals of this process.
        server.capture_signals = contextlib.nullcontext  # type: ignore[method-assign]
    await asyncio.gather(*(server.serve() for server in servers))


@dataclass(frozen=True)
class Outside:
    folder: Path
    model: str
    servers: dict[str, str]

    def records(self, file: str) -> list[dict[str, Any]]:
        path = self.folder / file
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _free_ports(count: int) -> list[int]:
    holders = [socket.create_server(("127.0.0.1", 0)) for _ in range(count)]
    ports = [holder.getsockname()[1] for holder in holders]
    for holder in holders:
        holder.close()
    return ports


@contextmanager
def outside(folder: Path) -> Iterator[Outside]:
    folder.mkdir()
    ports = _free_ports(1 + len(SERVERS))
    with (folder / "log").open("wb") as log:
        process = subprocess.Popen([sys.executable, "-m", "tests.support.run_outside", str(folder), *map(str, ports)], stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 60
            for port in ports:
                while True:
                    with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), timeout=1):
                        break
                    assert process.poll() is None and time.monotonic() < deadline, (folder / "log").read_text(encoding="utf-8")[-2000:]
                    time.sleep(0.05)
            yield Outside(folder, f"http://127.0.0.1:{ports[0]}/v1", {name: f"http://127.0.0.1:{port}/mcp" for name, port in zip(SERVERS, ports[1:], strict=True)})
        finally:
            process.kill()
            process.wait(20)


if __name__ == "__main__":
    asyncio.run(_serve(Path(sys.argv[1]), [int(port) for port in sys.argv[2:]]))
