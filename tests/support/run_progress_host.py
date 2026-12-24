"""A trusted host for saved progress. Each spawned process executes one stretch of a Run and ends."""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any, TypeVar
from unittest.mock import patch

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from agent.component.base import ComponentBase
from agent.component.variable_assigner import VariableAssigner
from api.db.db_models import User
from api.db.run_models import Run, RunEvent, RunInteraction, RunLease, RunNodeResult, RunOutbox, RunProgress
from api.db.services.canvas_run_access import web_access
from api.identity.legacy_owner import principal_from_legacy_owner_context
from api.identity.principal import AuthenticationSource
from api.run_platform.access import Access
from api.run_platform.lease import Held, begin, take_over
from api.run_platform.progress import Sessions, advance
from tests.support.canvas_path_reset import dag_dsl

T = TypeVar("T")
GENERATION = "verified-epoch"
LEFT, RIGHT, AGAIN = "UserFillUp:left", "UserFillUp:right", "UserFillUp:again"
GOOD, BAD, COUNT = "VariableAssigner:good", "VariableAssigner:bad", "VariableAssigner:count"


def flow() -> dict[str, Any]:
    """Two forms with one field name, a parallel pair, then the same form in both rounds of a loop."""
    loop, step, answer = "Loop:repeat", "LoopItem:step", "Message:answer"
    dsl = dag_dsl({"begin": [LEFT, RIGHT], LEFT: [GOOD], RIGHT: [BAD], GOOD: [loop], BAD: [loop], loop: [answer], step: [AGAIN], AGAIN: [COUNT], COUNT: [], answer: []})
    nodes = dsl["components"]
    for form in (LEFT, RIGHT, AGAIN):
        nodes[form]["obj"]["params"]["inputs"] = {"name": {"type": "line", "name": "Private field"}}
    for child in (step, AGAIN, COUNT):
        nodes[child]["parent_id"] = loop
    nodes[loop]["obj"]["params"]["maximum_loop_count"] = 2
    for name, value in {"seen": [], "alias": [], "big": 1e22}.items():
        dsl["variables"][name] = {"type": "array" if isinstance(value, list) else "number", "value": value}
        dsl["globals"]["env." + name] = value
    # ``alias`` names the very list that the loop extends in later processes.
    nodes[GOOD]["obj"]["params"]["variables"].append({"variable": "env.alias", "operator": "overwrite", "parameter": "env.seen"})
    # The graph itself is JSONB, where 1e22 is already an integer. The division makes a float that JSONB would lose again.
    nodes[GOOD]["obj"]["params"]["variables"].append({"variable": "env.big", "operator": "/=", "parameter": 1})
    nodes[COUNT]["obj"]["params"]["variables"].append({"variable": "env.seen", "operator": "append", "parameter": "env.big"})
    nodes[answer]["obj"]["params"]["content"] = [f"{{{LEFT}@name}}/{{{RIGHT}@name}}/{{{AGAIN}@name}}/{{env.good}}{{env.bad}}{{env.count}}/{{env.alias}}"]
    return dsl


async def owner_access(db: AsyncSession, owner: str) -> Access:
    person = await db.get(User, owner)
    assert person
    identity = await db.run_sync(lambda sync: principal_from_legacy_owner_context(sync, person, AuthenticationSource.WEB_SESSION))
    assert identity
    return web_access(identity, person.access_token)


def hosted(url: str, call: Callable[[Sessions], Awaitable[T]]) -> T:
    async def invoke() -> T:
        engine = create_async_engine(url, hide_parameters=True, connect_args={"application_name": "progress-host"})
        try:
            return await call(async_sessionmaker(engine, expire_on_commit=False, autoflush=False))
        finally:
            await engine.dispose()

    # Async psycopg cannot run on the Proactor loop.
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None) as runner:
        return runner.run(invoke())


@dataclass(frozen=True)
class Job:
    url: str = field(repr=False)
    owner: str
    run_id: str
    calls: Path
    version: int | None = None
    held: Held | None = None
    hang: str = ""
    # Continue a Run that nobody executes, under the fence it has now.
    behind: int | None = None


@contextmanager
def recorded(job: Job) -> Iterator[None]:
    """Append every invocation to one file, so it survives the process that made it."""
    sync, native, assigned = ComponentBase.invoke, ComponentBase.invoke_async, VariableAssigner._invoke

    def note(node: str) -> None:
        with job.calls.open("a", encoding="utf-8") as out:
            out.write(node + "\n")

    def invoke(self: ComponentBase, **kwargs: Any) -> Any:
        note(self._id)
        return sync(self, **kwargs)

    async def invoke_async(self: ComponentBase, **kwargs: Any) -> Any:
        note(self._id)
        return await native(self, **kwargs)

    def hanging(self: VariableAssigner, **kwargs: Any) -> None:
        if self._id == job.hang:
            time.sleep(60)
        assigned(self, **kwargs)

    with patch.object(ComponentBase, "invoke", invoke), patch.object(ComponentBase, "invoke_async", invoke_async), patch.object(VariableAssigner, "_invoke", hanging):
        yield


async def take(sessions: Sessions, job: Job) -> Held:
    async with sessions() as db, db.begin():
        access = await owner_access(db, job.owner)
        if job.behind is not None:
            held = await take_over(db, access, GENERATION, job.run_id, expected_fence=job.behind, owner="another-host")
            assert held is not None
            return held
        assert job.version is not None
        return await begin(db, access, GENERATION, job.run_id, expected_version=job.version, owner="progress-host")


def expire(engine: sa.Engine, run_id: str) -> None:
    """The holder did not renew. Only the stored deadline moves, never a clock."""
    with engine.begin() as db:
        db.execute(sa.update(RunLease).where(RunLease.run_id == run_id, RunLease.until.is_not(None)).values(until=sa.func.clock_timestamp()))


async def execute(sessions: Sessions, job: Job, holding: Callable[[Held], None] = lambda held: None) -> tuple[str, list[tuple[int, dict[str, Any]]]]:
    events: list[tuple[int, dict[str, Any]]] = []

    async def emit(step: int, event: dict[str, Any]) -> None:
        events.append((step, event))

    async with sessions() as db, db.begin():
        access = await owner_access(db, job.owner)
    held = job.held or await take(sessions, job)
    holding(held)
    outcome = await advance(sessions, access, GENERATION, held, user_id=job.owner, emit=emit)
    return outcome, events


def _child(pipe: Connection, job: Job) -> None:
    import pytest_socket

    pytest_socket.enable_socket()
    pytest_socket.socket_allow_hosts(["127.0.0.1", "::1", "localhost"], allow_unix_socket=True)
    with recorded(job):
        outcome, events = hosted(job.url, lambda sessions: execute(sessions, job, pipe.send))
    pipe.send((os.getpid(), outcome, events))


@dataclass
class Stretch:
    """One process. ``held`` is known as soon as it owns the Run."""

    process: Any
    pipe: Connection
    held: Held

    def finish(self) -> tuple[str, list[tuple[int, dict[str, Any]]]]:
        assert self.pipe.poll(60), "The executor did not finish"
        pid, outcome, events = self.pipe.recv()
        self.process.join(timeout=20)
        assert self.process.exitcode == 0 and pid == self.process.pid != os.getpid()
        return outcome, events

    def kill(self) -> None:
        self.process.kill()
        self.process.join(timeout=20)
        assert self.process.exitcode not in (0, None)


@contextmanager
def spawned(job: Job) -> Iterator[Stretch]:
    ctx = multiprocessing.get_context("spawn")
    rx, tx = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_child, args=(tx, job))
    process.start()
    tx.close()
    try:
        assert rx.poll(100), "The executor did not start"
        yield Stretch(process, rx, rx.recv())
    finally:
        if process.is_alive():
            process.kill()
        process.join(timeout=20)
        rx.close()


def calls(path: Path) -> Counter[str]:
    return Counter(path.read_text(encoding="utf-8").split()) if path.exists() else Counter()


_TABLES = {Run: Run.id, RunLease: RunLease.run_id, RunEvent: RunEvent.run_id, RunInteraction: RunInteraction.run_id, RunProgress: RunProgress.run_id, RunNodeResult: RunNodeResult.run_id}


def rows(engine: sa.Engine, run_id: str) -> dict[str, list[Any]]:
    """Every committed fact about one Run, for exact comparison only."""
    with engine.connect() as reader:
        reader.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        found = {
            model.__tablename__: [tuple(row) for row in reader.execute(sa.select(model.__table__).where(column == run_id).order_by(*model.__table__.primary_key))] for model, column in _TABLES.items()
        }
        outbox = sa.select(RunOutbox.__table__).join(RunEvent, RunEvent.id == RunOutbox.event_id).where(RunEvent.run_id == run_id).order_by(RunEvent.seq, RunOutbox.topic)
        return found | {"outbox": [tuple(row) for row in reader.execute(outbox)]}


def saved(engine: sa.Engine, run_id: str) -> tuple[int | None, set[str]]:
    with Session(engine) as reader:
        step = reader.scalar(sa.select(RunProgress.step).where(RunProgress.run_id == run_id))
        return step, set(reader.scalars(sa.select(RunNodeResult.node_id).where(RunNodeResult.run_id == run_id)))


def until(engine: sa.Engine, run_id: str, node: str) -> None:
    deadline = time.monotonic() + 30
    while node not in saved(engine, run_id)[1]:
        assert time.monotonic() < deadline, "The node result was not saved"
        time.sleep(0.05)


@contextmanager
def refused(engine: sa.Engine, table: str, condition: str = "TRUE") -> Iterator[None]:
    """The database itself rejects matching writes after they passed every check."""
    assert str(engine.url.database).startswith("multirag_test_")
    with engine.begin() as db:
        db.exec_driver_sql("CREATE FUNCTION progress_refused() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'controlled rollback'; END $$")
        db.exec_driver_sql(f"CREATE TRIGGER progress_refused AFTER INSERT OR UPDATE ON usr_ai.{table} FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION progress_refused()")
    try:
        yield
    finally:
        with engine.begin() as db:
            db.exec_driver_sql(f"DROP TRIGGER progress_refused ON usr_ai.{table}")
            db.exec_driver_sql("DROP FUNCTION progress_refused()")
