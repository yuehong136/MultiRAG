"""Push a model gateway past the number of sockets one ``select()`` call takes on Windows, and see whether it survives.

Not collected by pytest. A gateway is started in a child process through the
production ``api.model_gateway.server.serve``, with an in-memory store, on a
free local port; this process plays its callers and the model service behind
it. Nothing leaves the machine and no database or Redis is needed.

    PYTHONPATH=. uv run --no-sync python tests/manual/model_gateway_socket_limit.py

Three scenarios, each against a gateway of its own (``--scenario`` narrows the run):

- ``loop``: a model with two deployments, the first of which points back at
  the gateway itself. Without loop detection the call re-enters the gateway
  until the process runs out of sockets; this is what ended the data plane on
  2026-11-26 and 2026-12-02.
- ``flood``: ``--connections`` callers (default 600) call at once a model
  whose service does not answer for ``--hold`` seconds.
- ``idle``: as many callers connect and send nothing.

The run passes when every gateway is still running and answering ``/healthz``
afterwards, the looping call was answered by the real deployment, and the
callers beyond the gateway's connection limit were told so with a 503 (a flood
of more than a few hundred refusals at once is cut off without an answer). The
select() limit exists on Windows only; elsewhere the gateway has no connection
limit unless ``--max-connections`` sets one, and the flood is then simply
served (raise ``ulimit -n`` above twice ``--connections`` first).
"""

import argparse
import asyncio
import collections
import contextlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

KEY = "gw-socket-limit-key"
LOOPING, SLOW, PLAIN = "looping-model", "slow-model", "plain-model"
SCENARIOS = ("loop", "flood", "idle")
ROOT = Path(__file__).resolve().parents[2]
_FATAL = "too many file descriptors in select()"


# -- the gateway under test (child process) -----------------------------------------------------------------------------


def serve(port: int, upstream_port: int, max_connections: int) -> None:
    from datetime import datetime, timedelta

    from api.model_gateway import errors, server
    from api.model_gateway.app import create_app
    from api.model_gateway.catalog import UpstreamTarget
    from api.model_gateway.limits import QuotaUse
    from api.model_gateway.store import Caller, KeyUsage, PublicModel, RequestLogEntry, ResolvedModel
    from common.app_config import ModelGatewayConfig

    itself, real = "a" * 32, "b" * 32

    class Store:
        """One key; ``LOOPING`` has a deployment that points back at this gateway and is tried before the real one."""

        async def authenticate(self, authorization: str | None) -> Caller:
            if authorization != f"Bearer {KEY}":
                raise errors.invalid_api_key()
            return Caller(key_id="k" * 32, tenant_id="tenant-socket-limit", key_name="socket-limit", allow_all_models=True)

        async def visible_models(self, caller: Caller) -> list[PublicModel]:
            return [PublicModel(name, 1700000000) for name in (LOOPING, SLOW, PLAIN)]

        async def resolve_deployments(self, caller: Caller, name: str, model_type: str) -> list[ResolvedModel]:
            service = ResolvedModel(real, name, model_type, UpstreamTarget(real, "VLLM", name, f"http://127.0.0.1:{upstream_port}/v1", "upstream-key"), order=2)
            if name != LOOPING:
                return [service]
            # The lower order is always tried first, as a deployment is while the other one rests after a failed health check.
            return [ResolvedModel(itself, name, model_type, UpstreamTarget(itself, "OpenAI-API-Compatible", name, f"http://127.0.0.1:{port}/v1", KEY), order=1), service]

        async def record(self, entry: RequestLogEntry) -> None:
            return None

        async def quota_used_since(self, key_id: str, unit: str, since: datetime) -> int:
            return 0

        async def usage_since(self, key_id: str, since: datetime) -> KeyUsage:
            return KeyUsage()

        async def open_quota_window(self, key_id: str, window: str, span: timedelta, now: datetime) -> datetime:
            return now

        async def quota_uses(self, caller: Caller, now: datetime) -> list[QuotaUse]:
            return []

        async def search_settings(self, caller: Caller) -> None:
            return None

    settings = ModelGatewayConfig(
        enabled=True,
        host="127.0.0.1",
        http_port=port,
        state_store="memory",
        health_check_interval_seconds=0.0,
        price_map_refresh_hours=0.0,
        messages_api_warm_up=False,
        codex_release_files_url="",
        **({"max_connections": max_connections} if max_connections else {}),
    )
    server.serve(create_app(store=Store(), config=settings), settings)


# -- the model service and the callers (this process) -------------------------------------------------------------------


class ModelService:
    """Answers every chat completion; calls to ``SLOW`` wait until ``release`` is set."""

    def __init__(self) -> None:
        self.calls: collections.Counter[str] = collections.Counter()
        self.waiting = 0
        self.most_waiting = 0
        self.release = asyncio.Event()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                length = next((int(line.split(b":", 1)[1]) for line in head.split(b"\r\n") if line.lower().startswith(b"content-length:")), 0)
                model = json.loads(await reader.readexactly(length)).get("model", "")
                self.calls[model] += 1
                if model == SLOW:
                    self.waiting += 1
                    self.most_waiting = max(self.most_waiting, self.waiting)
                    try:
                        await self.release.wait()
                    finally:
                        self.waiting -= 1
                answer = json.dumps(
                    {
                        "id": "chatcmpl-socket-limit",
                        "object": "chat.completion",
                        "model": model,
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "pong"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                    }
                ).encode()
                writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: %d\r\n\r\n" % len(answer) + answer)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError, ValueError):
            pass
        finally:
            writer.close()


async def call(port: int, model: str, *, timeout: float) -> tuple[str, bytes]:
    """One chat completion on a connection of its own: the HTTP status, or how the connection ended without one."""
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 30)
    except (OSError, TimeoutError):
        return "no connection", b""
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": "ping"}]}).encode()
    head = f"POST /v1/chat/completions HTTP/1.1\r\nhost: 127.0.0.1:{port}\r\nauthorization: Bearer {KEY}\r\ncontent-type: application/json\r\ncontent-length: {len(body)}\r\nconnection: close\r\n\r\n"
    try:
        writer.write(head.encode() + body)
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(-1), timeout)
    except TimeoutError:
        return "no answer", b""
    except (ConnectionError, OSError):
        return "reset", b""
    finally:
        writer.close()
    if not raw.startswith(b"HTTP/"):
        return "closed", b""
    return raw.split(b" ", 2)[1].decode(), raw.partition(b"\r\n\r\n")[2]


async def healthy(port: int) -> bool:
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 5)
    except (OSError, TimeoutError):
        return False
    try:
        writer.write(f"GET /healthz HTTP/1.1\r\nhost: 127.0.0.1:{port}\r\nconnection: close\r\n\r\n".encode())
        await writer.drain()
        return (await asyncio.wait_for(reader.read(-1), 10)).startswith(b"HTTP/1.1 200")
    except (ConnectionError, OSError, TimeoutError):
        return False
    finally:
        writer.close()


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class Gateway:
    """The child process serving one scenario; its output goes to files under ``out``."""

    def __init__(self, name: str, upstream_port: int, out: Path, max_connections: int) -> None:
        self.port = _free_port()
        self.log = out / f"{name}.gateway.log"
        self._output = self.log.open("wb")
        environment = {**os.environ, "PYTHONPATH": str(ROOT), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost", "PYTHONUNBUFFERED": "1"}
        command = [sys.executable, str(Path(__file__).resolve()), "--serve", str(self.port), "--upstream-port", str(upstream_port), "--max-connections", str(max_connections)]
        self._process = subprocess.Popen(command, cwd=ROOT, env=environment, stdin=subprocess.DEVNULL, stdout=self._output, stderr=subprocess.STDOUT)

    @property
    def running(self) -> bool:
        return self._process.poll() is None

    async def started(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while self.running and time.monotonic() < deadline:
            if await healthy(self.port):
                return True
            await asyncio.sleep(0.5)
        return False

    async def verdict(self) -> dict[str, Any]:
        """Whether the gateway outlived the scenario; when it did not, the last line it wrote."""
        await asyncio.sleep(1.0)
        running = self.running
        answering = running and await healthy(self.port)
        if running:
            self._process.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._process.wait(30)
        self._output.close()
        lines = self.log.read_text(encoding="utf-8", errors="replace").strip().splitlines()
        report: dict[str, Any] = {"gateway_running": running, "gateway_answering": answering, "select_limit_hit": any(_FATAL in line for line in lines)}
        if not running:
            report["exit_code"], report["last_line"] = self._process.returncode, lines[-1] if lines else ""
        return report


async def loop_scenario(gateway: Gateway, service: ModelService, arguments: argparse.Namespace) -> dict[str, Any]:
    status, _body = await call(gateway.port, LOOPING, timeout=arguments.hold + 60)
    return {"answer": status, "calls_that_reached_the_service": service.calls[LOOPING], "passed": status == "200" and service.calls[LOOPING] == 1}


async def flood_scenario(gateway: Gateway, service: ModelService, arguments: argparse.Namespace) -> dict[str, Any]:
    calls = [asyncio.create_task(call(gateway.port, SLOW, timeout=arguments.hold + 120)) for _ in range(arguments.connections)]
    await asyncio.sleep(arguments.hold)
    held, running_while_held = service.most_waiting, gateway.running
    service.release.set()
    answers = await asyncio.gather(*calls)
    counts = collections.Counter(status for status, _ in answers)
    refusal = next((body.decode("utf-8", "replace") for status, body in answers if status == "503"), "")
    # Callers are served, told that the gateway is full, or cut off; none is left waiting, and some were told unless all were served.
    passed = running_while_held and set(counts) <= {"200", "503", "closed", "reset"} and counts["200"] > 0 and (counts["503"] > 0 or counts["200"] == arguments.connections)
    return {"callers": arguments.connections, "answers": dict(counts), "held_by_the_service_at_once": held, "running_while_held": running_while_held, "refusal": refusal, "passed": passed}


async def idle_scenario(gateway: Gateway, service: ModelService, arguments: argparse.Namespace) -> dict[str, Any]:
    opened: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
    for _ in range(arguments.connections):
        with contextlib.suppress(OSError, TimeoutError):
            opened.append(await asyncio.wait_for(asyncio.open_connection("127.0.0.1", gateway.port), 30))
    await asyncio.sleep(arguments.hold)
    running_while_held = gateway.running
    turned_away = 0
    for reader, _writer in opened:
        with contextlib.suppress(TimeoutError, ConnectionError, OSError):
            turned_away += (await asyncio.wait_for(reader.read(64), 0.01)).startswith(b"HTTP/1.1 503")
    for _reader, writer in opened:
        writer.close()
    await asyncio.sleep(1.0)
    served_afterwards = (await call(gateway.port, PLAIN, timeout=30))[0]
    return {
        "connections": len(opened),
        "turned_away_with_503": turned_away,
        "running_while_held": running_while_held,
        "call_afterwards": served_afterwards,
        "passed": running_while_held and served_afterwards == "200",
    }


async def drive(arguments: argparse.Namespace) -> int:
    out = Path(arguments.out) if arguments.out else Path(tempfile.mkdtemp(prefix="gateway-socket-limit-"))
    out.mkdir(parents=True, exist_ok=True)
    scenarios = {"loop": loop_scenario, "flood": flood_scenario, "idle": idle_scenario}
    failed = False
    for name in arguments.scenario or SCENARIOS:
        service = ModelService()
        listener = await asyncio.start_server(service.handle, "127.0.0.1", 0, backlog=4096)
        gateway = Gateway(name, listener.sockets[0].getsockname()[1], out, arguments.max_connections)
        try:
            if not await gateway.started(arguments.start_timeout):
                report: dict[str, Any] = {"passed": False, "error": "the gateway did not start"}
            else:
                report = await scenarios[name](gateway, service, arguments)
            report.update(await gateway.verdict())
        finally:
            service.release.set()
            listener.close()
        report["passed"] = bool(report["passed"]) and report["gateway_running"] and report["gateway_answering"]
        failed = failed or not report["passed"]
        print(json.dumps({"scenario": name, **report, "log": str(gateway.log)}, ensure_ascii=False), flush=True)
    print("result: " + ("FAILED" if failed else "OK"), flush=True)
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--scenario", action="append", choices=SCENARIOS, help="run only this scenario (repeatable)")
    parser.add_argument("--connections", type=int, default=600, help="callers in the flood and idle scenarios")
    parser.add_argument("--hold", type=float, default=5.0, help="seconds the connections are held open")
    parser.add_argument("--max-connections", type=int, default=0, help="model_gateway.max_connections of the gateway under test; 0 keeps the default")
    parser.add_argument("--start-timeout", type=float, default=300.0, help="seconds to wait for a gateway to start")
    parser.add_argument("--out", help="directory for the gateways' output; a temporary one by default")
    parser.add_argument("--serve", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--upstream-port", type=int, default=0, help=argparse.SUPPRESS)
    arguments = parser.parse_args()
    if arguments.serve:
        serve(arguments.serve, arguments.upstream_port, arguments.max_connections)
        return 0
    return asyncio.run(drive(arguments))


if __name__ == "__main__":
    sys.exit(main())
