"""Real worker and dispatcher processes, started as an operator does, that fail where a test wants."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import random
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout, suppress
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import patch

import psutil
import redis
import sqlalchemy as sa

from api.run_platform.tools import Tools
from common.config_utils import CONFIGS
from common.constants import MCPServerType
from tests.support.canvas_path_reset import dag_dsl
from tests.support.overlay_environment import without_overrides
from tests.support.run_bench import FORM, READS
from tests.support.run_outside import Outside

GOOD, BAD, SAY, LOOP, STEP, COUNT, ROUND, END = (
    "VariableAssigner:good",
    "VariableAssigner:bad",
    "Message:say",
    "Loop:repeat",
    "LoopItem:step",
    "VariableAssigner:count",
    "Message:round",
    "Message:end",
)
# Everything happens ten times sooner. Tests that measure a promise use the real limits.
FAST: dict[str, Any] = {"lease": timedelta(seconds=3), "renew": 1.0, "unconfirmed": 2.0, "scan": 0.5, "avoid": 1.0}


def full() -> dict[str, Any]:
    """A form, two nodes at once, a message, three rounds with a message in each, and a last message."""
    dsl = dag_dsl({"begin": [FORM], FORM: [GOOD, BAD], GOOD: [SAY], BAD: [SAY], SAY: [LOOP], LOOP: [END], STEP: [COUNT], COUNT: [ROUND], ROUND: [], END: []})
    nodes = dsl["components"]
    nodes[FORM]["obj"]["params"]["inputs"] = {"name": {"type": "line", "name": "Private field"}}
    for child in (STEP, COUNT, ROUND):
        nodes[child]["parent_id"] = LOOP
    nodes[LOOP]["obj"]["params"]["maximum_loop_count"] = 3
    for node, text in {SAY: f"{{{FORM}@name}}: ", ROUND: "[{env.count}]", END: " {env.good}{env.bad}{env.count}"}.items():
        nodes[node]["obj"]["params"]["content"] = [text]
    return dsl


# What one Run of ``full`` invokes after its form and says, whoever executes it. As in v1, the
# form is asked once more for its answer, and the loop looks once more whether it is done.
INVOKED = Counter({FORM: 1, GOOD: 1, BAD: 1, SAY: 1, LOOP: 1, STEP: 4, COUNT: 3, ROUND: 3, END: 1})
SAID = "synthetic-name: [1][2][3] 113"


@dataclass(frozen=True)
class Faults:
    # Report this point and stay there: "claimed", "node:<id>", "before:<step>",
    # "after:<step>", "ending", "ended", and around the writes of an Agent
    # "asked:<turn>", "kept:<turn>", "called:<turn>.<slot>", "known:<turn>.<slot>". An action
    # that has its permit and has not left yet is at "permitted:<turn>.<slot>". A settler can
    # be at "asking", "answered" before it writes that down, "told" behind that, and "deciding"
    # with every lock of its decision in its hands.
    at: str = ""
    # How long it stays there. A frozen process goes on after it has been thawed.
    stay: float = 3600
    # How long an unknown outcome is looked up, instead of the real limit.
    reconcile: float = 0
    # How long an observer waits for the outcome of somebody else, instead of the real limit.
    observe: float = 0
    # A node that is asked to stop does so. A deaf one never looks.
    deaf: bool = False
    # The whole process ends whenever this node starts.
    crash: str = ""
    # Every node takes up to this many seconds.
    slow: float = 0


def _install(folder: Path, name: str, faults: Faults) -> None:
    from agent.component.base import ComponentBase
    from api.run_platform import progress, sending, turns, worker

    invoke, invoke_async = ComponentBase.invoke, ComponentBase.invoke_async
    boundary, advance, finish, execute = progress.PostgresJournal.boundary, worker.advance, worker.finish, worker.execute
    turn, perform, permit = turns.TurnJournal.turn, turns.TurnJournal.perform, sending.Sending._permit
    sending.RECONCILE, turns.OBSERVE = faults.reconcile or sending.RECONCILE, faults.observe or turns.OBSERVE

    def note(file: str, run_id: str, what: str) -> None:
        with (folder / file).open("a", encoding="utf-8") as out:
            out.write(f"{run_id} {what} {name}\n")

    async def reach(point: str, run_id: str) -> None:
        if faults.at == point:
            note("reached", run_id, point)
            await asyncio.sleep(faults.stay)

    def node(self: ComponentBase) -> float:
        run_id = self._canvas.task_id
        note("calls", run_id, self._id)
        if faults.crash == self._id:
            os._exit(9)
        if faults.at == "node:" + self._id:
            note("reached", run_id, faults.at)
            while faults.deaf or not self.is_canceled():
                time.sleep(0.05)
        return random.uniform(0, faults.slow)

    def hooked(self: ComponentBase, **kwargs: Any) -> Any:
        time.sleep(node(self))
        return invoke(self, **kwargs)

    async def hooked_async(self: ComponentBase, **kwargs: Any) -> Any:
        await asyncio.sleep(node(self))
        return await invoke_async(self, **kwargs)

    async def saving(self: Any, step: int, document: str) -> None:
        await reach(f"before:{step}", self._execution.held.run_id)
        await boundary(self, step, document)
        await reach(f"after:{step}", self._execution.held.run_id)

    async def keeping(self: Any, step: int, node: str, number: int, *args: Any) -> Any:
        await reach(f"asked:{number}", self._execution.held.run_id)
        saved = await turn(self, step, node, number, *args)
        await reach(f"kept:{number}", self._execution.held.run_id)
        return saved

    async def performing(self: Any, request: Any, call: Any) -> str:
        place = f"{request.turn}.{request.slot}"

        async def called() -> Any:
            result = await call()
            await reach("called:" + place, self._execution.held.run_id)
            return result

        saved = await perform(self, request, called)
        await reach("known:" + place, self._execution.held.run_id)
        return saved

    async def permitting(self: Any, arguments: dict[str, Any]) -> Any:
        allowed = await permit(self, arguments)
        await reach(f"permitted:{self._request.turn}.{self._request.slot}", self._execution.held.run_id)
        return allowed

    async def advancing(*args: Any, **kwargs: Any) -> Any:
        await reach("claimed", args[3].run_id)
        return await advance(*args, **kwargs)

    async def finishing(*args: Any, **kwargs: Any) -> None:
        await reach("ending", args[3].run_id)
        await finish(*args, **kwargs)

    async def executing(host: Any, sessions: Any, job: Any, leaving: Any) -> str:
        result = await execute(host, sessions, job, leaving)
        if result == "finished":
            await reach("ended", job.held.run_id)
        return result

    ComponentBase.invoke = hooked
    ComponentBase.invoke_async = hooked_async
    progress.PostgresJournal.boundary = saving
    turns.TurnJournal.turn, turns.TurnJournal.perform, sending.Sending._permit = keeping, performing, permitting  # type: ignore[method-assign]
    for attribute, value in {"advance": advancing, "finish": finishing, "execute": executing}.items():
        setattr(worker, attribute, value)


def _install_settler(folder: Path, name: str, faults: Faults) -> None:
    from api.run_platform import settler

    ask, answer, settle = settler.ask, settler.Settler._answer, settler.settle

    async def reach(point: str, run_id: str) -> None:
        if faults.at == point:
            with (folder / "reached").open("a", encoding="utf-8") as out:
                out.write(f"{run_id} {point} {name}\n")
            await asyncio.sleep(faults.stay)

    async def asking(sessions: Any, generation: str, enquiry: Any, question: Any) -> Any:
        await reach("asking", enquiry.run_id)
        finding = await ask(sessions, generation, enquiry, question)
        if finding is not None:
            await reach("answered", enquiry.run_id)
        return finding

    async def answering(self: Any, enquiry: Any, question: Any) -> bool:
        known = await answer(self, enquiry, question)
        if known:
            await reach("told", enquiry.run_id)
        return known

    async def settling(db: Any, generation: str, run_id: str) -> Any:
        if faults.at == "told":
            # Its other loop would decide before anyone could end the process.
            await asyncio.sleep(faults.stay)
        result = await settle(db, generation, run_id)
        if result in ("cancelled", "interrupted"):
            await db.flush()
            await reach("deciding", run_id)
        return result

    settler.ask, settler.Settler._answer, settler.settle = asking, answering, settling  # type: ignore[method-assign]


def _connect(outside: Outside) -> None:
    """Agents of this process reach only that provider and those servers."""
    from common import safe_mcp_http
    from tests.compat.mcp.loopback_transport import fixture_destinations
    from tests.support.agent_turns import configured_agent
    from tests.support.model_http import admit_model

    def server(key: str) -> Any:
        return SimpleNamespace(id=key, name=key, url=outside.servers[key], server_type=MCPServerType.STREAMABLE_HTTP, headers={}, variables={})

    configured_agent(setattr, outside.model, server)
    admit_model(setattr, outside.model)
    with fixture_destinations([*outside.servers.values()]):
        admitted = safe_mcp_http.assert_url_is_safe
    safe_mcp_http.assert_url_is_safe = admitted


def _child(arguments: list[str], url: str, generation: str, valkey: dict[str, Any], limits: dict[str, Any], faults: Faults, folder: Path, name: str, outside: Outside | None, tools: Tools) -> None:
    import pytest_socket

    pytest_socket.enable_socket()
    pytest_socket.socket_allow_hosts(["127.0.0.1", "::1", "localhost"], allow_unix_socket=True)
    with (folder / f"{name}.log").open("w", encoding="utf-8", buffering=1) as log, redirect_stderr(log), redirect_stdout(log):
        from api.db import db_models
        from api.run_platform import assembly, enquiry, settler, worker
        from api.run_platform.__main__ import main
        from common import app_config

        # Only the addresses and the declared tools differ from what the command line would read.
        pilot = app_config.RunPlatformConfig(generation=generation)
        settings = app_config.get_app_config().model_copy(update={"redis": app_config.RedisConfig(**valkey), "run_platform": pilot})
        assembly.declared_tools = lambda config: tools
        with patch.object(db_models, "DATABASE_URL", url), patch.object(app_config, "get_app_config", lambda: settings):
            (_install_settler if arguments[0] == "settler" else _install)(folder, name, faults)
            if outside is not None:
                _connect(outside)
            enquiry.TURN = limits.pop("turn", enquiry.TURN)
            for owner, part in ((worker, "Limits"), (settler, "Pace")):
                setattr(owner, part, partial(getattr(owner, part), **limits))
            code = main(arguments)
    raise SystemExit(code)


def _context() -> Any:
    """Importing the executor takes far longer than a lease. Where possible, do it once and fork."""
    if sys.platform != "linux":
        return multiprocessing.get_context("spawn")
    context = multiprocessing.get_context("forkserver")
    context.set_forkserver_preload(["api.run_platform.worker", "api.run_platform.dispatcher", "api.db.services.canvas_run_access", "tests.support.run_processes"])
    return context


@dataclass
class Member:
    name: str
    process: Any
    log: Path
    # Its end is part of the test.
    ending: bool = False

    @property
    def text(self) -> str:
        return self.log.read_text(encoding="utf-8") if self.log.exists() else ""

    def started(self) -> Member:
        until(lambda: "_started" in self.text or not self.process.is_alive(), 100, f"{self.name} did not start")
        assert self.process.is_alive(), self.text[-2000:]
        return self

    def kill(self) -> None:
        self.ending = True
        self.process.kill()
        self.process.join(20)
        assert self.process.exitcode not in (0, None)

    def freeze(self) -> None:
        psutil.Process(self.process.pid).suspend()

    def thaw(self) -> None:
        psutil.Process(self.process.pid).resume()

    def leave(self, seconds: float = 30) -> int | None:
        """Ask as a service manager does. Windows knows no such request."""
        self.ending = True
        self.process.terminate()
        self.process.join(seconds)
        code: int | None = self.process.exitcode
        return code


def until(check: Callable[[], Any], seconds: float, message: str) -> float:
    started = time.monotonic()
    while not check():
        assert time.monotonic() - started < seconds, message
        time.sleep(0.05)
    return time.monotonic() - started


class Crew:
    """All processes of one ledger, their logs, and what their nodes did."""

    def __init__(self, url: sa.URL, generation: str, folder: Path, valkey: dict[str, Any]) -> None:
        assert str(url.database).startswith("multirag_test_")
        self.url, self.generation, self.folder, self.valkey = url, generation, folder, valkey
        self.outside: Outside | None = None
        self.tools = READS
        self.members: list[Member] = []
        self._context = _context()

    def _start(self, arguments: list[str], limits: dict[str, Any], faults: Faults) -> Member:
        name = f"{arguments[0]}-{len(self.members)}"
        url = self.url.render_as_string(hide_password=False)
        process = self._context.Process(target=_child, args=(arguments, url, self.generation, self.valkey, limits, faults, self.folder, name, self.outside, self.tools))
        process.start()
        member = Member(name, process, self.folder / f"{name}.log")
        self.members.append(member)
        return member

    def worker(self, faults: Faults = Faults(), *, slots: int = 4, drain: bool = False, **limits: Any) -> Member:
        return self._start(["worker", "--slots", str(slots), *(["--drain"] if drain else [])], limits, faults)

    def spare(self, faults: Faults = Faults(), **options: Any) -> Member:
        """A worker that is ready and takes nothing before ``thaw``. Starting one can take longer than a lease."""
        member = self.worker(faults, **options).started()
        member.freeze()
        return member

    def settler(self, faults: Faults = Faults(), **pace: Any) -> Member:
        return self._start(["settler"], pace, faults)

    def dispatcher(self) -> Member:
        return self._start(["dispatcher"], {}, Faults())

    @contextmanager
    def command(self, *arguments: str) -> Iterator[subprocess.Popen[bytes]]:
        """The exact command of an operator, with nothing patched and a configuration of its own."""
        database = CONFIGS["postgresql"] | {"host": self.url.host, "port": self.url.port, "user": self.url.username, "password": self.url.password, "dbname": self.url.database}
        overlay, log = self.folder / f"{arguments[0]}.json", self.folder / f"{arguments[0]}-command.log"
        # It holds credentials, and the loader insists on a private file.
        overlay.touch(mode=0o600)
        overlay.write_text(json.dumps({"postgresql": database, "redis": self.valkey, "run_platform": {"generation": self.generation}}), encoding="utf-8")
        with log.open("wb") as out:
            process = subprocess.Popen(
                [sys.executable, "-m", "api.run_platform", *arguments],
                env={**without_overrides(["postgresql", "redis", "run_platform"]), "MULTIRAG_CONFIG_OVERLAY_FILE": str(overlay)},
                stdout=out,
                stderr=subprocess.STDOUT,
            )
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(20)
            overlay.unlink()

    def retire(self, engine: int) -> int | None:
        member = self._start(["retire", "--engine", str(engine)], {}, Faults())
        member.ending = True
        member.process.join(100)
        code: int | None = member.process.exitcode
        return code

    def until(self, check: Callable[[], Any], seconds: float, message: str) -> float:
        """Wait, but not for a process that has died without being told to."""

        def ready() -> Any:
            for member in self.members:
                assert member.ending or member.process.is_alive(), f"{member.name} ended with {member.process.exitcode}: {member.text[-1500:]}"
            return check()

        return until(ready, seconds, message)

    def _lines(self, file: str) -> list[tuple[str, str, str]]:
        path = self.folder / file
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        return [(run_id, what, name) for run_id, what, name in (line.split(" ") for line in lines)]

    def calls(self, run_id: str) -> Counter[str]:
        return Counter(what for run, what, _ in self._lines("calls") if run == run_id)

    def reached(self) -> dict[str, tuple[str, str]]:
        """Which Run is held at which point by which process."""
        return {name: (run_id, what) for run_id, what, name in self._lines("reached")}

    def all_held(self, member: Member) -> set[str]:
        """Every Run that this process holds at its point."""
        return {run_id for run_id, _, name in self._lines("reached") if name == member.name}

    def held(self, member: Member, seconds: float = 100) -> str:
        """The Run that this process holds at its point."""
        self.until(lambda: member.name in self.reached(), seconds, f"{member.name} did not reach its point")
        return self.reached()[member.name][0]

    def close(self, *secrets: str) -> None:
        for member in self.members:
            if member.process.is_alive():
                with suppress(psutil.Error):
                    member.thaw()
                member.process.kill()
            member.process.join(20)
        for member in self.members:
            assert not any(secret in member.text for secret in secrets), f"{member.name} logged private content"


@dataclass
class Valkey:
    """The configured server behind a local port that can go away or fall silent."""

    configuration: dict[str, Any] = field(repr=False)
    mode: Literal["forward", "refuse", "silent"] = "forward"

    def __post_init__(self) -> None:
        host, _, port = str(self.configuration["host"]).rpartition(":")
        self._target = (host, int(port))
        self._sockets: set[socket.socket] = set()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def through(self) -> dict[str, Any]:
        """The configuration that goes through this port."""
        return self.configuration | {"host": f"127.0.0.1:{self.port}"}

    @contextmanager
    def direct(self) -> Iterator[redis.Redis]:
        conf = self.configuration
        with redis.Redis(
            host=self._target[0], port=self._target[1], db=int(conf.get("db", 1)), username=conf.get("username") or None, password=conf.get("password") or None, decode_responses=True
        ) as client:
            yield client

    def switch(self, mode: Literal["forward", "refuse", "silent"]) -> None:
        self.mode = mode
        if mode == "refuse":
            for connection in list(self._sockets):
                with suppress(OSError):
                    connection.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        self._listener.close()
        self.switch("refuse")

    def _accept(self) -> None:
        while True:
            try:
                near, _ = self._listener.accept()
            except OSError:
                return
            if self.mode == "refuse":
                near.close()
                continue
            far = socket.create_connection(self._target, timeout=5)
            far.settimeout(None)
            for source, sink in ((near, far), (far, near)):
                self._sockets.add(source)
                threading.Thread(target=self._pump, args=(source, sink), daemon=True).start()

    def _pump(self, source: socket.socket, sink: socket.socket) -> None:
        try:
            while data := source.recv(65536):
                # Silent swallows what it reads. The connection stays open, and nobody answers.
                if self.mode == "forward":
                    sink.sendall(data)
        except OSError:
            pass
        finally:
            for one in (source, sink):
                self._sockets.discard(one)
                with suppress(OSError):
                    one.close()
