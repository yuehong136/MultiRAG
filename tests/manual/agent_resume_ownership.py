"""Check who may resume a waiting Canvas across API processes.

Use an explicit private overlay for disposable loopback services, including an
empty Valkey database. See tests/manual/README.md. Exit 1 means an ownership
invariant failed. No business model or remote tool is used.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import multiprocessing
import os
import secrets
import socket
import tempfile
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any
from uuid import uuid4

import requests
import sqlalchemy as sa
from pytest_socket import socket_allow_hosts
from sqlalchemy.orm import Session

from tests.support.agent_resume import FORM, workflow
from tests.support.resource_journal import ResourceJournal

RUN = "/chat/completions"


def save(path: Path, value: object) -> None:
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(value, indent=2, ensure_ascii=False))
    pending.replace(path)


def await_release(gate: Path) -> None:
    deadline = time.monotonic() + 75
    while gate.exists():
        assert time.monotonic() < deadline, "The other process did not release the synthetic tool"
        time.sleep(0.02)


def replica_key(agent: str, owner: str) -> str:
    # Read Valkey independently, without bootstrapping the API in the parent.
    return f"canvas:replica:{agent}:{owner}:{owner}"


def serve(work: Path, listener: socket.socket, ready: Connection, actors: list[str]) -> None:
    """Start one independent Python API. Pause inside the local tool after its effect."""
    os.environ["MULTIRAG_CONFIG_OVERLAY_FILE"] = str(work / "scratch.json")
    socket_allow_hosts(["127.0.0.1", "::1", "localhost"], allow_unix_socket=True)
    import pytest
    import uvicorn

    from common.config_utils import CONFIGS

    assert CONFIGS["postgresql"]["dbname"].startswith("multirag_test_")
    from agent.canvas import Canvas
    from agent.component.agent_with_tools import Agent
    from api import apps
    from api.apps.services.canvas_replica_service import CanvasReplicaService
    from api.db.db_models import engine
    from tests.support.deferred_message import Probe, Tool
    from tests.support.event_loop import UVICORN_LOOP
    from tests.support.uvicorn_runtime import run_server

    assert engine.url.database == CONFIGS["postgresql"]["dbname"]
    assert replica_key("a", "u") == CanvasReplicaService._replica_key("a", "u", "u")
    pid = os.getpid()
    gate = work / f"{pid}.hold"
    with pytest.MonkeyPatch.context() as patch:
        probe = Probe(patch, "plain")

        class Count(Tool):
            def __init__(self, node: Agent) -> None:
                super().__init__(probe)
                assert isinstance(node._canvas, Canvas)
                self.canvas = node._canvas

            async def invoke_async(self) -> str:
                result = await super().invoke_async()
                effect = {"pid": pid, "task": self.canvas.task_id, "values": self.canvas.globals["env.decisions"]}
                save(work / f"{self.canvas._id}-{uuid4().hex}.effect", effect)
                await asyncio.to_thread(await_release, gate)
                return result

        patch.setattr(Agent, "_load_tool_obj", lambda node, spec: Count(node))
        server = uvicorn.Server(uvicorn.Config(apps.app, lifespan="off", log_level="error", loop=UVICORN_LOOP))
        ready.send([apps.manager.create_access_token(data={"sub": actor}) for actor in actors])
        ready.close()
        run_server(server, sockets=[listener])


class Server:
    def __init__(self, work: Path, actors: list[str], journal: ResourceJournal, cleanup: ExitStack) -> None:
        ctx = multiprocessing.get_context("spawn")
        self.journal = journal
        reader, writer = ctx.Pipe(duplex=False)
        self.ready = reader
        cleanup.callback(reader.close)
        with socket.socket() as listener, writer:
            journal.event("reserve-api", bind="127.0.0.1:0")
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
            self.process = ctx.Process(target=serve, args=(work, listener, writer, actors))
            self.process.start()
            cleanup.callback(self.stop)
            self.closed = False
        self.gate = work / f"{self.process.pid}.hold"
        journal.event("api-start", pid=self.process.pid, port=self.port)

    def start(self) -> None:
        assert self.ready.poll(180), "API bootstrap timeout"
        self.auth = self.ready.recv()
        deadline = time.monotonic() + 30
        while self.process.is_alive() and time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("API listener unavailable")

    def stop(self, *, crash: bool = False) -> None:
        if self.closed:
            return
        if self.process.is_alive():
            if crash:
                self.process.kill()
            else:
                self.process.terminate()
            self.process.join(15)
            if self.process.is_alive():
                self.process.kill()
                self.process.join(10)
        assert not self.process.is_alive()
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", self.port)) != 0
        self.closed = True
        self.journal.event("api-absent", pid=self.process.pid, port=self.port, exit=self.process.exitcode, crash=crash)

    def post(self, suffix: str, payload: dict[str, Any], *, actor: int = 0) -> requests.Response:
        with requests.Session() as client:
            client.trust_env = False
            return client.post(f"http://127.0.0.1:{self.port}/api/v1/agents{suffix}", headers={"Authorization": f"Bearer {self.auth[actor]}"}, json=payload, timeout=90)


def read_state(engine: sa.Engine, redis: Any, agent: str, owner: str) -> dict[str, Any]:
    from api.db.db_models import AgentExecutionOrigin, API4Conversation

    def state(dsl: Any) -> dict[str, Any]:
        if isinstance(dsl, str):
            dsl = json.loads(dsl)
        return {"path": dsl["path"], "history": dsl["history"], "values": dsl["globals"]["env.decisions"], "sys.history": dsl["globals"]["sys.history"]}

    rows = {}
    with Session(engine) as db:
        for row in db.scalars(sa.select(API4Conversation).where(API4Conversation.dialog_id == agent)):
            origin = db.get(AgentExecutionOrigin, row.id)
            assert origin is not None and origin.platform_user_id == owner
            rows[row.id] = {"round": row.round, "messages": row.message, "error": row.errors, "origin": origin.snapshot_digest, **state(row.dsl)}
    replica = json.loads(redis.get(replica_key(agent, owner)))
    return {"sql": rows, "replica": state(replica["dsl"])}


def submit(server: Server, call: dict[str, Any], value: str | None = None, *, actor: int = 0) -> dict[str, Any]:
    request = {**call, "query": value or call.get("query", "start")}
    if value:
        request["inputs"] = {"decision": {"type": "line", "value": value}}
    response = server.post(RUN, request, actor=actor)
    sse = response.headers["Content-Type"].startswith("text/event-stream")
    result: dict[str, Any] = {"pid": server.process.pid, "status": response.status_code, "sse": sse, "body": response.text}
    if sse:
        frames = [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:") and line[5:].strip() != "[DONE]"]
        events = [frame["event"] for frame in frames]
        result["events"] = events
        result["success"] = events.count("workflow_finished") == 1 and "error" not in events and response.text.endswith("data:[DONE]\n\n")
        result["waiting"] = events.count("user_inputs") == 1 and "error" not in events and response.text.endswith("data:[DONE]\n\n")
    else:
        payload = response.json()
        result["code"] = payload["retcode"]
        event = (payload.get("data") or {}).get("event")
        result["success"] = payload["retcode"] == 0 and event in ("message_end", "workflow_finished")
        result["waiting"] = payload["retcode"] == 0 and event == "user_inputs"
    return result


def effects(work: Path, agent: str) -> list[dict[str, Any]]:
    return [json.loads(receipt.read_text()) for receipt in sorted(work.glob(f"{agent}-*.effect"))]


def run_case(servers: tuple[Server, Server], work: Path, out: Path, owner: str, engine: sa.Engine, redis: Any, surface: str, stream: bool, case: str) -> list[str]:
    from api.db.db_models import UserCanvasVersion
    from core.utils.task_runtime import binding_key

    slow, fast = servers
    name = f"{surface}-{'stream' if stream else 'json'}-{case}"
    published = case == "stale-version"
    response = slow.post("", {"title": name, "dsl": workflow(), "release": published})
    assert response.status_code == 200 and response.json()["retcode"] == 0, response.text
    agent = response.json()["data"]["id"]
    call: dict[str, Any] = {"agent_id": agent, "stream": stream}
    if surface == "session":
        res = slow.post(f"/{agent}/sessions", {"release": published})
        assert res.status_code == 200 and res.json()["retcode"] == 0, res.text
        call["session_id"] = res.json()["data"]["id"]

    def read() -> dict[str, Any]:
        return read_state(engine, redis, agent, owner)

    def active(snapshot: dict[str, Any]) -> dict[str, Any]:
        return snapshot["sql"][call["session_id"]] if surface == "session" else snapshot["replica"]

    record: dict[str, Any] = {"request": call, "pending": submit(slow, call), "before": read()}
    assert record["pending"]["waiting"] and active(record["before"])["path"] == [FORM] and not effects(work, agent), record
    denied = submit(fast, call, "foreign", actor=1)
    # Draft errors retain the legacy HTTP 200 envelope. Both reject with RetCode.OPERATING_ERROR.
    assert denied["status"] == (403 if surface == "session" else 200) and denied.get("code") == 103 and read() == record["before"] and not effects(work, agent), denied
    record["denied"] = denied
    if published:
        with engine.begin() as conn:
            result = conn.execute(sa.update(UserCanvasVersion).where(UserCanvasVersion.user_canvas_id == agent, UserCanvasVersion.release.is_(True)).values(release=False))
            assert result.rowcount == 1
        expired = submit(fast, call, "old")
        assert expired["status"] == 409 and read() == record["before"] and not effects(work, agent), expired
        record["revoked"] = expired
    elif case == "once":
        result_ok = submit(fast, call, "valid")
        assert result_ok["success"] and active(read())["values"] == ["valid"] and len(effects(work, agent)) == 1, result_ok
        record["valid"] = result_ok
    else:
        slow.gate.touch()
        with ThreadPoolExecutor(max_workers=1) as pool:
            inflight = pool.submit(submit, slow, call, "first")
            try:
                deadline = time.monotonic() + 45
                while not effects(work, agent):
                    if inflight.done():
                        raise AssertionError(inflight.result())
                    assert time.monotonic() < deadline
                    time.sleep(0.02)
                first = effects(work, agent)
                assert len(first) == 1 and first[0]["values"] == ["first"] and first[0]["pid"] == slow.process.pid
                key = binding_key(first[0]["task"])
                binding = json.loads(redis.get(key))
                assert binding["resource_id"] == agent and binding["state"] == "active"
                record["owner"] = {"task": first[0]["task"], "state": binding["state"]}
                if case == "expiry":
                    assert redis.pexpire(key, 1)
                    while redis.exists(key):
                        assert time.monotonic() < deadline
                        time.sleep(0.01)
                if case == "crash":
                    slow.stop(crash=True)
                    assert redis.exists(key)
                    try:
                        inflight.result()
                    except requests.RequestException as failure:
                        record["closed"] = type(failure).__name__
                    assert "closed" in record
                record["binding_exists_at_retry"] = bool(redis.exists(key))
                record["during"] = read()
                assert active(record["during"])["path"] == [FORM]
                record["second"] = submit(fast, call, "first" if case in ("same", "crash") else "second")
                record["after_second"] = read()
            finally:
                slow.gate.unlink(missing_ok=True)
            if case != "crash":
                record["first"] = inflight.result()
    record.update(final=read(), effects=effects(work, agent))
    failures = []
    if case not in ("once", "stale-version"):
        if case == "expiry" and record["first"]["success"]:
            failures.append("expired-success")
        if case in ("different", "same") and not any(record[k]["success"] for k in ("first", "second")):
            failures.append("no-completed-response")
        if len(record["effects"]) != 1:
            failures.append("repeated-tool")
        if record["second"]["success"] and record.get("first", {}).get("success"):
            failures.append("two-successes")
        if record["second"]["success"] and active(record["after_second"]) != active(record["final"]):
            failures.append("overwrote-result")
    if case in ("once", "expiry"):
        # Replay an already accepted input, or the losing request after its binding was lost.
        record["retry"] = submit(fast, call, "valid" if case == "once" else "first")
        record.update(after_retry=read(), effects_after_retry=effects(work, agent))
        if len(record["effects_after_retry"]) != len(record["effects"]):
            failures.append("replayed-tool")
    record["violations"] = failures
    save(out / f"{name}.json", record)
    print(name, len(record["effects"]), failures, flush=True)
    return [f"{name}/{item}" for item in failures]


@contextmanager
def fixture(work: Path, out: Path, overlay: dict[str, Any], actors: list[str], journal: ResourceJournal) -> Iterator[tuple[sa.Engine, Any]]:
    from api.db.db_models import Tenant, User, UserTenant
    from core.utils.redis_conn import REDIS_CONN
    from tests.support.database import scratch_database

    redis = REDIS_CONN.REDIS
    assert redis is not None and redis.dbsize() == 0, "Requires an empty disposable Valkey database"
    with scratch_database(out) as engine:
        with Session(engine) as db:
            for user in actors:
                db.add(User(id=user, email=f"{user}@test.invalid", nickname="Test", password="unused", access_token="active"))
                db.add(Tenant(id=user, name="Test", llm_id="", embd_id="", asr_id="", img2txt_id="", parser_ids="naive"))
                db.add(UserTenant(id=uuid4().hex, user_id=user, tenant_id=user, role="owner", invited_by=user))
            db.commit()
        config = {**overlay, "postgresql": {**overlay["postgresql"], "dbname": engine.url.database}}
        journal.event("reserve-private-overlay", path=str(work / "scratch.json"))
        with (work / "scratch.json").open("x") as writer:
            writer.write(json.dumps(config))
        try:
            yield engine, redis
        finally:
            from api.db.db_models import UserCanvas
            from core.utils.task_runtime import TASK_RUNTIME_PREFIX, binding_key

            with Session(engine) as reader:
                agents = list(reader.scalars(sa.select(UserCanvas.id).where(UserCanvas.user_id.in_(actors))))
            tasks = {json.loads(receipt.read_text())["task"] for receipt in work.glob("*.effect")}
            for key in redis.scan_iter(match=f"{TASK_RUNTIME_PREFIX}*"):
                binding = redis.get(key)
                if binding is not None and json.loads(binding)["resource_id"] in agents:
                    tasks.add(key.removeprefix(TASK_RUNTIME_PREFIX))
            keys = {replica_key(agent, actors[0]) for agent in agents}
            keys.update(binding_key(task) for task in tasks)
            keys.update(f"{task}-cancel" for task in tasks)
            log_prefixes = tuple([f"{task}-" for task in tasks] + [f"agent-log-task:{agent}:" for agent in agents])
            keys.update(key for key in redis.scan_iter() if key.startswith(log_prefixes))
            if keys:
                deleted = redis.delete(*keys)
            else:
                deleted = 0
            journal.event("valkey-cleanup", keys=deleted, remaining=redis.dbsize())
            assert redis.dbsize() == 0
            (work / "scratch.json").unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--disposable", action="store_true", required=True, help="The supplied overlay points at dedicated disposable services.")
    args = parser.parse_args()
    if not __debug__:
        parser.error("This check needs Python assertions. Disable optimized mode.")
    os.umask(0o077)
    out = args.out.resolve()
    out.mkdir(mode=0o700, parents=True)
    os.environ["REST_DOCUMENT_RESOURCE_DIR"] = str(out / "ledger")
    os.environ["MULTIRAG_SECRET_KEY"] = secrets.token_hex(32)
    os.environ["DOC_ENGINE"] = "milvus"
    os.environ["STORAGE_IMPL"] = "MINIO"
    socket_allow_hosts(["127.0.0.1", "::1", "localhost"], allow_unix_socket=True)
    from common.config_utils import CONFIGS, _load_external_config_overlay
    from tests.support.services import split_address

    overlay = _load_external_config_overlay()
    for section, key in (("postgresql", "host"), ("redis", "host"), ("minio", "host"), ("milvus", "hosts")):
        assert overlay[section] == CONFIGS[section] and split_address(overlay[section][key], 0)[0] == "127.0.0.1"
    ports = [overlay["postgresql"]["port"], *(split_address(overlay[section][key], 0)[1] for section, key in (("redis", "host"), ("minio", "host"), ("milvus", "hosts")))]
    assert all(1024 <= int(port) <= 65535 and int(port) not in (5432, 6379, 9000, 19530) for port in ports), "Dedicated loopback ports required"
    journal = ResourceJournal("agent-resume")
    actors = [uuid4().hex, uuid4().hex]
    failures = []
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp).resolve()
        with fixture(work, out, overlay, actors, journal) as (engine, redis), ExitStack() as cleanup:
            a, b = (Server(work, actors, journal, cleanup) for _ in range(2))
            a.start()
            b.start()
            for surface in ("session", "draft"):
                for stream in (True, False):
                    for case in ("once", "same", "different", "expiry"):
                        failures.extend(run_case((a, b), work, out, actors[0], engine, redis, surface, stream, case))
            run_case((a, b), work, out, actors[0], engine, redis, "session", True, "stale-version")
            failures.extend(run_case((a, b), work, out, actors[0], engine, redis, "session", True, "crash"))
            c = Server(work, actors, journal, cleanup)
            c.start()
            failures.extend(run_case((b, c), work, out, actors[0], engine, redis, "draft", False, "crash"))
    save(out / "summary.json", {"violations": failures})
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
