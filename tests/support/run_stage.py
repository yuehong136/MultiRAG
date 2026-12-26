"""The whole pilot in processes of its own, for a real browser in front of it.

It is started by hand, needs the configured PostgreSQL and Valkey, and leaves
nothing behind::

    python -m tests.support.run_stage <empty folder>

The first line it prints is JSON with the addresses, the agents and a sign-in.
Requests to ``control`` then do what a test wants to happen behind the page::

    POST /worker  {"at": "node:...", "slots": 1}    start one, see ``Faults``
    POST /kill    {"name": "worker-3"}              no farewell
    POST /api     {"do": "start" | "stop" | "kill", "enabled": true, "agents": [...]}
    POST /valkey  {"mode": "refuse"}
    POST /run     {"agent": "bank", "text": "..."}   the pilot itself accepts no actions yet
    GET  /facts                                     every Run, and what the bank did
    POST /quit
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import socket
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import redis
import sqlalchemy as sa

from api.db.db_models import UserCanvas
from api.db.run_models import Run
from api.run_platform.stream import streams
from common.config_utils import CONFIGS
from tests.support.overlay_environment import without_overrides
from tests.support.run_bench import BANK, Bench, banking, bench, serve, working
from tests.support.run_outside import Outside, outside
from tests.support.run_pilot import signed_in
from tests.support.run_processes import Crew, Faults, Valkey, full, until

# A database of the server that nobody else uses, so that no key of a running service is touched.
VALKEY_DB = 9
OVERLAY = "MULTIRAG_CONFIG_OVERLAY_FILE"


def _free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as place:
        return int(place.getsockname()[1])


class Stage:
    def __init__(self, lab: Bench, crew: Crew, valkey: Valkey, world: Outside, folder: Path) -> None:
        self.lab, self.crew, self.valkey, self.world, self.folder = lab, crew, valkey, world, folder
        self.port = _free_port()
        self.api: subprocess.Popen[bytes] | None = None
        self.targets = {"trip": lab.canvas(_named(full())), "reader": lab.canvas(_named(working({"mcp-a": ("look",)}))), "bank": lab.canvas(_named(working(BANK)))}
        with lab.engine.begin() as db:
            for title, target in self.targets.items():
                db.execute(sa.update(UserCanvas).where(UserCanvas.id == target["id"]).values(title=title))
        serve(lab.engine, lab.owner, world.servers)
        self.token = signed_in(lab)

    def _overlay(self, enabled: bool, agents: list[str]) -> Path:
        url = self.lab.engine.url
        database = CONFIGS["postgresql"] | {"host": url.host, "port": url.port, "user": url.username, "password": url.password, "dbname": url.database}
        pilot = {
            "enabled": enabled,
            "generation": self.lab.generation,
            "active_key_id": "k1",
            "keyring": {"k1": base64.urlsafe_b64encode(b"\1" * 32).decode()},
            "agents": [self.targets[name]["id"] for name in agents],
            "tools": [{"server_id": "mcp-a", "url": self.world.servers["mcp-a"], "tool": "look"}],
        }
        own = json.loads((self.folder / "own.json").read_text(encoding="utf-8"))
        return _private(self.folder / "overlay.json", own | {"postgresql": database, "redis": self.valkey.through, "run_platform": pilot})

    def start_api(self, enabled: bool = True, agents: tuple[str, ...] = ("trip", "reader")) -> None:
        """The main application itself, with its other routes. Its background jobs belong to other features."""
        assert self.api is None
        command = [sys.executable, "-m", "uvicorn", "api.apps:app", "--host", "127.0.0.1", "--port", str(self.port), "--lifespan", "off"]
        with (self.folder / "api.log").open("ab") as log:
            self.api = subprocess.Popen(
                command, env={**without_overrides(["postgresql", "redis", "run_platform"]), OVERLAY: str(self._overlay(enabled, list(agents)))}, stdout=log, stderr=subprocess.STDOUT
            )

        def answers() -> bool:
            assert self.api is not None and self.api.poll() is None, (self.folder / "api.log").read_text(encoding="utf-8")[-3000:]
            try:
                socket.create_connection(("127.0.0.1", self.port), 1).close()
            except OSError:
                return False
            return True

        until(answers, 120, "The API did not start")

    def stop_api(self, *, kill: bool = False) -> int:
        assert self.api is not None
        (self.api.kill if kill else self.api.terminate)()
        code = self.api.wait(40)
        self.api = None
        return code

    def facts(self) -> dict[str, Any]:
        with self.lab.engine.connect() as db:
            rows = db.execute(sa.select(Run.id, Run.status).order_by(Run.created_at)).all()
        return {
            "runs": [{"id": row.id, "status": row.status, "calls": dict(self.crew.calls(row.id))} for row in rows],
            "effects": self.world.records("effects"),
            "reached": self.crew.reached(),
        }

    def do(self, path: str, given: dict[str, Any]) -> Any:
        match path:
            case "/worker":
                slots = given.pop("slots", 4)
                return self.crew.worker(Faults(**given), slots=slots).started().name
            case "/settler":
                return self.crew.settler().started().name
            case "/kill":
                next(one for one in self.crew.members if one.name == given["name"]).kill()
            case "/api":
                do = given.pop("do")
                return self.start_api(**given) if do == "start" else self.stop_api(kill=do == "kill")
            case "/valkey":
                self.valkey.switch(given["mode"])
            case "/run":
                return self.lab.start(self.targets[given["agent"]], given["text"])
            case "/facts":
                return self.facts()
            case _:
                raise LookupError(path)
        return None


def _named(dsl: dict[str, Any]) -> dict[str, Any]:
    """What the editor stores beside the components, so that the pages of v1 can draw it."""
    dsl["graph"] = {
        "nodes": [{"id": key, "type": "beginNode" if key == "begin" else "messageNode", "position": {"x": 0, "y": 0}, "data": {"label": key.split(":")[0], "name": key}} for key in dsl["components"]],
        "edges": [],
    }
    return dsl


@contextmanager
def stage(folder: Path) -> Iterator[Stage]:
    valkey = Valkey(dict(CONFIGS["redis"]))
    assert int(CONFIGS["redis"]["db"]) == VALKEY_DB
    try:
        with valkey.direct() as client:
            assert client.dbsize() == 0, f"Database {VALKEY_DB} of the configured Valkey is in use"
        with bench(folder / "database") as lab, outside(folder / "outside") as world:
            (folder / "crew").mkdir()
            crew = Crew(lab.engine.url, lab.generation, folder / "crew", valkey.through)
            crew.outside, crew.tools, lab.tools = world, banking(), banking()
            value = Stage(lab, crew, valkey, world, folder)
            try:
                yield value
            finally:
                if value.api is not None:
                    value.stop_api(kill=True)
                crew.close()
                for name in ("overlay.json", "own.json"):
                    (folder / name).unlink(missing_ok=True)
                with valkey.direct() as client:
                    client.delete(*streams(lab.generation).values())
                    _forget(client)
    finally:
        valkey.close()


def _forget(client: redis.Redis) -> None:
    """The database was empty, so everything in it came from this stage."""
    for key in client.scan_iter(count=500):
        client.delete(key)


def _listen(value: Stage) -> None:
    going = True

    class Control(BaseHTTPRequestHandler):
        def _reply(self) -> None:
            nonlocal going
            given = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
            try:
                if self.path == "/quit":
                    going, answer, status = False, None, 200
                else:
                    answer, status = value.do(self.path, given), 200
            except Exception as error:  # the browser script reports it
                answer, status = f"{type(error).__name__}: {error}"[-3000:], 500
            body = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _reply

        def log_message(self, format: str, *args: Any) -> None:
            pass

    with HTTPServer(("127.0.0.1", 0), Control) as server:
        ready = {
            "api": f"http://127.0.0.1:{value.port}",
            "control": f"http://127.0.0.1:{server.server_port}",
            "token": value.token,
            "agents": {name: target["id"] for name, target in value.targets.items()},
        }
        print(json.dumps(ready), flush=True)
        while going:
            server.handle_request()


def _private(path: Path, content: dict[str, Any]) -> Path:
    """The configuration loader insists on a file that only its owner can read."""
    path.touch(mode=0o600)
    path.write_text(json.dumps(content), encoding="utf-8")
    return path


def main() -> None:
    folder = Path(sys.argv[1])
    if not folder.exists():
        # Begin again with a signing key of its own. The shared one belongs to the running services.
        folder.mkdir(mode=0o700)
        own = {"multirag": CONFIGS["multirag"] | {"secret_key": secrets.token_urlsafe(48)}, "redis": CONFIGS["redis"] | {"db": VALKEY_DB}}
        os.environ[OVERLAY] = str(_private(folder / "own.json", own))
        os.execv(sys.executable, [sys.executable, "-m", "tests.support.run_stage", str(folder)])
    with stage(folder) as value:
        value.crew.dispatcher().started()
        value.crew.settler().started()
        value.start_api()
        _listen(value)


if __name__ == "__main__":
    main()
