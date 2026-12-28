"""A real pair of HTTP servers plus independent SQL and trusted form host."""

from __future__ import annotations

import asyncio
import hashlib
import json
import multiprocessing
import secrets
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any, TypeVar
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import Session

from api.db.db_models import Tenant, User, UserCanvas, UserCanvasVersion, UserTenant
from api.db.run_models import Run, RunCommand, RunEvent, RunInteraction, RunIssuer, RunOutbox, RunPermit, RunRequest, RunSend
from api.db.services.canvas_run_access import web_access
from api.identity.legacy_owner import principal_from_legacy_owner_context
from api.identity.principal import AuthenticationSource
from api.run_platform import apply_run_event, ledger
from api.run_platform.admission import ROOT
from api.run_platform.commands import Receipt, Rejection, Reservation, RunResult, Ticket
from api.run_platform.domain import RunStatus
from api.run_platform.ledger import open_wait
from api.run_platform.tools import NO_TOOLS, Tools
from api.utils.web_session import new_session_marker
from tests.support.canvas_path_reset import dag_dsl
from tests.support.database import light_process, scratch_database
from tests.support.run_admission_probe import attach_clock, serve

T = TypeVar("T")
GENER = "verified-epoch"
FORMS = ("UserFillUp:first", "UserFillUp:second")
FIXTURE = json.loads((Path(__file__).parents[1] / "fixtures/run_platform/v2/admission.json").read_text(encoding="utf-8"))
SECRET_TEXT = "synthetic-private-run-payload"
OBSERVED = {"reason": "request_outcome_pending", "next_action": "retry_lookup"}


def graph() -> dict[str, Any]:
    first, second = FORMS
    result = dag_dsl({"begin": [first, second], first: [], second: []})
    for name, key, kind in ((first, "approved", "boolean"), (second, "count", "number")):
        result["components"][name]["obj"]["params"] = {"inputs": {"name": {"name": "Private field", "type": "line"}, key: {"name": key, "type": kind}}, "tips": "Private instructions"}
    return result


def race(left: Callable[[], T], right: Callable[[], T]) -> tuple[T, T]:
    barrier = threading.Barrier(2, timeout=10)

    def go(call: Callable[[], T]) -> T:
        barrier.wait()
        return call()

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.submit(go, left), pool.submit(go, right)
        return a.result(timeout=30), b.result(timeout=30)


def check(response: httpx.Response, status: int, code: str | None = None) -> dict[str, Any]:
    data: dict[str, Any] = response.json()
    assert response.status_code == status, (response.status_code, data.get("error", {}), status)
    if code:
        assert data["error"]["code"] == code
    return data


class Replica:
    def __init__(self, lab: Lab, current: str) -> None:
        self.lab, self.current = lab, current
        self.start()

    def start(self, *, only_current: bool = False) -> None:
        ctx = multiprocessing.get_context("spawn")
        self.hold, self.observed = ctx.Event(), ctx.Event()
        self.hold.set()
        self.name = "admission-" + uuid4().hex[:14]
        self.log = self.lab.evidence / (self.name + ".log")
        options = self.lab.options | {"name": self.name, "current": self.current}
        if only_current:
            options["keys"] = {self.current: options["keys"][self.current]}
        rx, tx = ctx.Pipe(duplex=False)
        self.process = ctx.Process(target=serve, args=(tx, options, self.hold, self.observed, self.log))
        self.process.start()
        tx.close()
        try:
            assert rx.poll(100), "API did not publish its bound port"
            port, self.tokens = rx.recv()
            for token in self.tokens.values():
                self.lab.hide(token)
            self.client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=15, trust_env=False)
            deadline = time.monotonic() + 20
            while True:
                try:
                    assert self.client.get(ROOT + "/missing").status_code == 401
                    break
                except httpx.TransportError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.02)
            self.lab.record("spawn", pid=self.process.pid, server=self.name, port=port, current=self.current)
        except BaseException:
            self.stop()
            raise
        finally:
            rx.close()

    def stop(self, *, kill: bool = False) -> None:
        if self.process.is_alive():
            if kill:
                self.process.kill()
            else:
                self.hold.set()
                self.process.terminate()
        self.process.join(timeout=12)
        if self.process.is_alive():
            self.process.kill()
            self.process.join(timeout=5)
        if hasattr(self, "client"):
            self.client.close()
        assert not self.process.is_alive()
        self.lab.record("stop", pid=self.process.pid, server=self.name, forced=kill, exit=self.process.exitcode)
        self.lab.assert_safe(self.log.read_text(encoding="utf-8"))

    def call(
        self, route: str, *, body: dict[str, Any] | None = None, role: str = "owner", key: str = "", headers: dict[str, str] | None = None, method: str = "POST", timeout: float = 15
    ) -> httpx.Response:
        actual = {"Authorization": "Bearer " + self.tokens[role], **(headers or {})}
        if key:
            actual["Idempotency-Key"] = key
        response = self.client.request(method, ROOT + route, json=body, headers=actual, timeout=timeout)
        assert response.headers["cache-control"] == "no-store"
        # Validate the bytes actually transmitted, including omitted optional
        # snapshot fields. The server's in-memory response is not the wire contract.
        if response.is_error:
            Rejection.model_validate_json(response.content)
        elif route == "/reservation-tickets":
            Ticket.model_validate_json(response.content)
        elif route in {"/request-keys", "/request-keys/receipt"}:
            Reservation.model_validate_json(response.content)
        elif route == "/receipt" or route.endswith(":abandon"):
            Receipt.model_validate_json(response.content)
        else:
            RunResult.model_validate_json(response.content)
        data = response.json()
        for field in ("reservation", "request_key"):
            if field in data:
                self.lab.hide(data[field])
                data[field] = "<redacted>"
        self.lab.assert_safe(json.dumps(data))
        self.lab.record(
            "http",
            server=self.name,
            role=role,
            method=method,
            route=route if not route.startswith("/request-keys/") or route.endswith("receipt") else "/request-keys/{ref}:abandon",
            status=response.status_code,
            body=data,
            location=response.headers.get("location"),
        )
        return response

    def ticket(self, role: str = "owner") -> str:
        return str(check(self.call("/reservation-tickets", role=role), 200)["reservation"])

    def register(self, binding: dict[str, Any], *, role: str = "owner", ticket: str | None = None) -> httpx.Response:
        return self.call("/request-keys", role=role, key=ticket or self.ticket(role), body=binding)

    def reserve(self, binding: dict[str, Any], role: str = "owner") -> dict[str, Any]:
        ticket = self.ticket(role)
        return check(self.register(binding, role=role, ticket=ticket), 201) | {"ticket": ticket}

    def lookup(self, row: dict[str, Any], *, role: str = "owner", original: bool = False, abandon: bool = False) -> httpx.Response:
        if original:
            return self.call("/request-keys/receipt", method="GET", headers={"Run-Reservation": row["ticket"]}, role=role)
        operation = {"Run-Operation": row["operation"]}
        if abandon:
            return self.call(f"/request-keys/{row['request_ref']}:abandon", role=role, headers=operation)
        return self.call("/receipt", method="GET", headers=operation | {"Run-Request-Ref": row["request_ref"]}, role=role)

    def read(self, identifier: str, role: str = "owner") -> httpx.Response:
        return self.call("/" + identifier, role=role, method="GET")

    def send(self, row: dict[str, Any], *, role: str = "owner", body: dict[str, Any] | None = None, run_id: str = "", timeout: float = 15) -> httpx.Response:
        op = row["operation"]
        route = {"message": "", "interaction": "/" + run_id + "/interactions", "cancel": "/" + run_id + ":cancel", "retry": "/" + run_id + ":retry"}[op]
        return self.call(route, body=body if body is not None else {"reason_code": "user_requested"}, role=role, key=row["request_key"], timeout=timeout)


class Lab:
    def __init__(self, engine: sa.Engine, evidence: Path, tools: Tools, generation: str) -> None:
        self.engine, self.evidence, self.generation = engine, evidence, generation
        self.mutex = threading.Lock()
        self.case = "setup"
        self.people = {role: (uuid4().hex, new_session_marker()) for role in ("owner", "admin", "foreign", "retiring", "successor")}
        self.owner = self.people["owner"][0]
        self.shift = multiprocessing.get_context("spawn").Value("i", 0)
        self.options: dict[str, Any] = {
            "shift": self.shift,
            "url": engine.url.render_as_string(hide_password=False),
            "owner": self.owner,
            "admin": self.people["admin"][0],
            "jwt": secrets.token_urlsafe(48),
            "keys": {name: (Fernet.generate_key(), secrets.token_bytes(32)) for name in ("v1", "v2")},
            "service": secrets.token_urlsafe(32),
            "people": self.people,
            "generation": generation,
            "tools": tools,
        }
        self.secret_values = {self.options["service"], self.options["jwt"], SECRET_TEXT, *(marker for _, marker in self.people.values())}
        self.seed()

    def record(self, category: str, **data: Any) -> None:
        with self.mutex, (self.evidence / "admission.jsonl").open("a", encoding="utf-8") as out:
            out.write(json.dumps({"test": self.case, "kind": category, **data}, ensure_ascii=False, default=str) + "\n")

    def assert_safe(self, value: str) -> None:
        with self.mutex:
            assert "Bearer " not in value and not any(secret in value for secret in self.secret_values), "unexpected sensitive material"

    def hide(self, value: str) -> None:
        # Compare live values in memory only. Check the complete log again at teardown.
        with self.mutex:
            self.secret_values.add(value)

    def seed(self) -> None:
        with Session(self.engine) as db, db.begin():
            now = db.execute(sa.select(sa.func.clock_timestamp(type_=sa.DateTime(timezone=True)))).scalar_one().astimezone(UTC)
            db.add(RunIssuer(id=1, generation=self.generation, mode="open", open_day=now.date(), retain_until=now))
            for uid, marker in self.people.values():
                db.add(User(id=uid, nickname="Same", email=uid + "@test.invalid", access_token=marker, is_authenticated=True, is_active=True, is_anonymous=False, status="1"))
                db.add(Tenant(id=uid, name=uid, parser_ids="naive", llm_id="none", embd_id="none", asr_id="none", img2txt_id="none", status="1"))
            db.flush()
            for uid, _ in self.people.values():
                db.add(UserTenant(id=uuid4().hex, user_id=uid, tenant_id=uid, invited_by=uid, role="owner", status="1"))
            db.add(UserTenant(id=uuid4().hex, user_id=self.people["admin"][0], tenant_id=self.owner, invited_by=self.owner, role="admin", status="1"))
            db.execute(sa.text("CREATE TABLE test_controls(role text,tenant_id text,agent text,active boolean NOT NULL,PRIMARY KEY(role,tenant_id,agent))"))

    def canvas(self, dsl: dict[str, Any] | None = None) -> None:
        self.agent, self.version = uuid4().hex, uuid4().hex
        dsl = dsl or graph()
        with Session(self.engine) as db, db.begin():
            db.add(UserCanvas(id=self.agent, user_id=self.owner, title=f"Pilot {self.agent}", permission="team", release=True, dsl=dsl))
            db.add(UserCanvasVersion(id=self.version, user_canvas_id=self.agent, dsl=dsl, release=True, title="Frozen"))
            for role in ("admin", "service"):
                db.execute(sa.text("INSERT INTO test_controls VALUES (:role,:tenant,:canvas,true)"), {"role": role, "tenant": self.owner, "canvas": self.agent})

    def message(self, mode: str = "published", thread: str = "") -> dict[str, Any]:
        target = {"type": "multirag.canvas", "id": self.agent, "mode": mode}
        if mode == "published":
            target["revision"] = self.version
        elif mode == "session":
            target["thread_id"] = thread
        return {"operation": "message", "target": target, "history_revision": 0}

    @staticmethod
    def create_body(binding: dict[str, Any], text: str = SECRET_TEXT) -> dict[str, Any]:
        return binding | {"input": {"parts": [{"type": "text", "text": text}]}}

    def create(self, mode: str = "published", thread: str = "") -> dict[str, Any]:
        binding = self.message(mode, thread)
        row = self.a.reserve(binding)
        response = self.b.send(row, body=self.create_body(binding))
        result = check(response, 202)
        assert result["request_ref"] == row["request_ref"] and response.headers["location"] == ROOT + "/" + result["run"]["id"]
        return result["run"]

    def host(self, fn: Callable[[AsyncSession], Awaitable[T]]) -> T:
        async def invoke() -> T:
            engine = create_async_engine(self.engine.url, hide_parameters=True, connect_args={"application_name": "admission-trusted-host"})
            attach_clock(engine, self.shift)
            try:
                async with AsyncSession(engine, expire_on_commit=False, autoflush=False) as db, db.begin():
                    return await fn(db)
            finally:
                await engine.dispose()

        return asyncio.run(invoke())

    def wait(self, run: dict[str, Any], prior: str | None = None, *, lifetime: timedelta = timedelta(minutes=30)) -> dict[str, Any]:
        async def checkpoint(db: AsyncSession) -> dict[str, Any]:
            person = await db.get(User, self.owner)
            assert person
            identity = await db.run_sync(lambda sync: principal_from_legacy_owner_context(sync, person, AuthenticationSource.WEB_SESSION))
            assert identity
            result = await open_wait(
                db,
                web_access(identity, person.access_token),
                self.generation,
                run["id"],
                expected_version=run["version"],
                previous_submission=prior,
                position=FORMS if prior else None,
                lifetime=lifetime,
            )
            return result.model_dump(mode="json", exclude_none=True)

        return self.host(checkpoint)

    def permitted(self, identifier: str, state: str = "open") -> str:
        """An action of this Run that was allowed to leave, and what is known about it. The graph of these tests has none."""
        command, digests = uuid4().hex, {"args_digest": "0" * 64, "policy_revision": "0" * 64}
        with Session(self.engine) as db, db.begin():
            now, run = db.scalars(sa.select(sa.func.clock_timestamp())).one(), db.get_one(Run, identifier)
            settled = None if state == "open" else now
            db.add(
                RunCommand(id=command, tenant_id=run.tenant_id, run_id=run.id, account_ref="bank-1", operation="pay", business_key=command, state=state, created_at=now, settled_at=settled, **digests)
            )
            db.flush()
            permit = RunPermit(id=uuid4().hex, command_id=command, fence=1, issued_at=now, send_before=now + timedelta(seconds=10), **digests)
            db.add(permit)
            db.flush()
            db.add(RunSend(permit_id=permit.id, attempt=1, fence=1, started_at=now))
        return command

    def proof(self, identifier: str) -> dict[str, Any]:
        """Only committed state. Never serialize keys, answers or checkpoints."""
        with Session(self.engine) as reader:
            reader.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            run = reader.get(Run, identifier)
            assert run
            events = list(reader.scalars(sa.select(RunEvent).where(RunEvent.run_id == identifier).order_by(RunEvent.seq)))
            waits = list(reader.scalars(sa.select(RunInteraction).where(RunInteraction.run_id == identifier).order_by(RunInteraction.occurrence)))
            outbox = reader.execute(
                sa.select(RunEvent.seq, RunOutbox.topic).join(RunOutbox, RunOutbox.event_id == RunEvent.id).where(RunEvent.run_id == identifier).order_by(RunEvent.seq, RunOutbox.topic)
            ).all()
            refs = list(reader.scalars(sa.select(RunRequest).where(RunRequest.run_id == identifier).order_by(RunRequest.id)))
            assert [e.seq for e in events] == list(range(1, run.last_seq + 1))
            projection = None
            for event in events:
                envelope = ledger.event_envelope(run, event)
                projection = apply_run_event(projection, envelope)
                assert apply_run_event(projection, envelope) == projection
                assert all(value not in envelope.model_dump_json() for value in [SECRET_TEXT, "Private instructions", "Private field", "request_key", "actor_ref"])
            assert projection and projection.lifecycle == ledger.lifecycle(run) and projection.last_event_seq == run.last_seq
            assert not reader.scalar(sa.select(RunOutbox.event_id).join(RunEvent, RunEvent.id == RunOutbox.event_id).where(RunEvent.run_id == identifier, RunOutbox.published_at.is_not(None)))
            assert [seq for seq, topic in outbox if topic == "event"] == [e.seq for e in events]
            assert [seq for seq, topic in outbox if topic == "ready"] == [e.seq for e in events if e.kind in {"run.queued", "interaction.submitted"}]
            assert sum(e.kind in {"run.completed", "run.failed", "run.interrupted", "run.cancelled"} for e in events) == int(run.terminal_at is not None)
            assert sum(e.kind == "run.cancel_requested" for e in events) == int(run.cancel_at is not None)
            assert all(r.accepted_at and r.request_digest and not r.sealed_key and not r.closed_at for r in refs)
            row = {
                "run_id": run.id,
                "status": run.status,
                "version": run.version,
                "fence": run.fence,
                "intent": run.cancel_at,
                "cutoff": run.cancel_cutoff,
                "reason": run.cancel_reason,
                "terminal": run.terminal_at,
                "events": [e.kind for e in events],
                "outbox": [tuple(x) for x in outbox],
                "waits": [[w.id, w.state, w.submission_id, w.applied_at] for w in waits],
                "receipts": [[r.id, r.operation, r.accepted_at, hashlib.sha256(r.actor_ref.encode()).hexdigest()[:12]] for r in refs],
            }
            self.record("sql", **row)
            return row

    a: Replica
    b: Replica


@contextmanager
def pair(evidence: Path, tools: Tools = NO_TOOLS, generation: str = GENER) -> Iterator[Lab]:
    with light_process(), scratch_database(evidence) as engine:
        lab = Lab(engine, evidence, tools, generation)
        with ThreadPoolExecutor(2) as pool:
            a = pool.submit(Replica, lab, "v1")
            b = pool.submit(Replica, lab, "v2")
        try:
            lab.a, lab.b = a.result(), b.result()
            yield lab
        finally:
            for job in (a, b):
                if job.exception() is None:
                    job.result().stop()
            lab.assert_safe((evidence / "admission.jsonl").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def pair_lab(tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest, postgres_service: None) -> Iterator[Lab]:
    output = request.config.getoption("--test-report-dir")
    parent = Path(output) if output else tmp_path_factory.mktemp("admission")
    with pair(parent / ("admission-" + uuid4().hex[:10])) as value:
        yield value


@pytest.fixture
def lab(pair_lab: Lab, request: pytest.FixtureRequest) -> Lab:
    pair_lab.case = request.node.name
    pair_lab.canvas()
    return pair_lab


def lose(lab: Lab, phase: str, do: Callable[[], httpx.Response]) -> None:
    """The actual HTTP client leaves without consuming even the status line."""
    lab.a.observed.clear()
    lab.a.hold.clear()
    try:
        with pytest.raises(httpx.ReadTimeout):
            do()
        assert lab.a.observed.is_set()
        lab.record("lost-response", phase=phase, server=lab.a.name)
    finally:
        lab.a.hold.set()


def answer_binding(wait: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    visible = wait["interaction"]
    key = {"interaction_id": visible["interaction_id"], "revision": visible["revision"]}
    return {"operation": "interaction", "run_id": wait["id"], **key}, key | {"response": FIXTURE["answer"]["response"]}


def cancel_binding(identifier: str) -> dict[str, str]:
    return {"operation": "cancel", "run_id": identifier}


async def other_finish(db: AsyncSession, identifier: str, *, pending: bool = False) -> bool:
    """Fixture for a competing terminal decision or an existing C1, never a worker."""
    run = await db.get(Run, identifier, with_for_update=True)
    assert run
    if run.status != "queued":
        return False
    now = await ledger.clock(db)
    if pending:
        run.cancel_at = now
        run.cancel_cutoff = now + timedelta(seconds=30)
        run.cancel_actor = "earlier-governance"
        run.cancel_reason = "revoked"
        await ledger.append(db, run, now, "run.cancel_requested", target=RunStatus.CANCEL_REQUESTED, data={"reason_code": "revoked"})
    else:
        await ledger.append(db, run, now, "run.started", target=RunStatus.RUNNING, data={"stage": "graph"})
        # A real T8 will also need a committed answer. Use only a synthetic
        # authoritative terminal part in this no-worker competition fixture.
        run.last_seq += 1
        part = RunEvent(id=uuid4().hex, tenant_id=run.tenant_id, run_id=run.id, seq=run.last_seq, kind="message.snapshot", created_at=now, data={"parts": [{"type": "text", "text": "control"}]})
        db.add(part)
        await db.flush()
        db.add(RunOutbox(event_id=part.id, topic="event", next_at=now))
        await ledger.append(db, run, now, "run.completed", target=RunStatus.COMPLETED, data={"snapshot_seq": part.seq})
    return True
