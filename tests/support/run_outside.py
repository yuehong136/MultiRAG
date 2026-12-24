"""A model provider and MCP servers in a process of their own, which no failure of a worker reaches.

They write down what arrives before they answer. The model follows a plan that
the question itself carries, so that no state has to be shared with a test::

    {"plan": [[["look", {"n": "$ask"}]]], "say": "done"}

Every inner list is one reply with its tool calls. ``$ask`` becomes the number
of the request, so a model that is asked again asks for something else.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SERVERS = ("mcp-a", "mcp-b")


def question(*plan: list[tuple[str, dict[str, Any]]], say: str = "done") -> str:
    return json.dumps({"plan": plan, "say": say})


def planned(number: int, messages: list[dict[str, Any]]) -> dict[str, Any]:
    """The reply to this request, given what it contains."""
    script = json.loads(next(message["content"] for message in messages if message["role"] == "user"))
    at = sum(message["role"] == "assistant" for message in messages)
    if at >= len(script["plan"]):
        return {"role": "assistant", "content": script["say"]}
    calls = [
        {"id": f"call-{at}-{number}-{slot}", "type": "function", "function": {"name": name, "arguments": json.dumps(_filled(args, number))}} for slot, (name, args) in enumerate(script["plan"][at])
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
        messages = (await request.json())["messages"]
        _note(folder, "asked", {"number": number, "results": [message["content"] for message in messages if message["role"] == "tool"]})
        reply = planned(number, messages)
        choice = {"index": 0, "message": reply, "finish_reason": "tool_calls" if reply.get("tool_calls") else "stop"}
        return JSONResponse({"id": "outside", "object": "chat.completion", "created": 1, "model": "test-model", "choices": [choice]})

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


async def _serve(folder: Path, ports: list[int]) -> None:
    import uvicorn

    applications = [_application(folder), *(_server(folder, name).streamable_http_app() for name in SERVERS)]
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
