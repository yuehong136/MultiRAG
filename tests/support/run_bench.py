"""Runs in a scratch database, without HTTP, for leases, workers and dispatchers."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, TypeVar
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from api.db.db_models import MCPServer, Tenant, User, UserCanvas, UserCanvasVersion, UserTenant
from api.db.run_models import (
    CanvasScope,
    Run,
    RunCommand,
    RunEvent,
    RunInteraction,
    RunIssuer,
    RunLease,
    RunNodeResult,
    RunOutbox,
    RunPermit,
    RunProgress,
    RunReceipt,
    RunSend,
    RunToolCall,
    RunTurn,
)
from api.db.services.canvas_run_access import background_access
from api.run_platform import admission, apply_run_event, ledger
from api.run_platform.access import Access
from api.run_platform.canvas import existing, source_for
from api.run_platform.commands import CanvasTarget, Refused, RunState, SubmitInteraction
from api.run_platform.execution import Execution, Sessions
from api.run_platform.lease import Candidate, Held, candidates, take
from api.run_platform.progress import advance
from api.run_platform.tools import Action, Approvals, ToolPolicy, Tools
from common.constants import MCPServerType
from tests.support.agent_turns import AGENT, agent_params
from tests.support.canvas_path_reset import dag_dsl
from tests.support.database import light_process, scratch_database

T = TypeVar("T")
Step = Callable[[AsyncSession], Awaitable[Any]]
PRIVATE = "synthetic-private-question"
FORM, COUNT, SAY, END = "UserFillUp:form", "VariableAssigner:count", "Message:say", "Message:end"
FILLED = {FORM: {"name": "synthetic-name"}}
ANSWER = f"hello {PRIVATE} synthetic-name1"
_BY_RUN = {
    Run: Run.id,
    RunLease: RunLease.run_id,
    RunEvent: RunEvent.run_id,
    RunInteraction: RunInteraction.run_id,
    RunProgress: RunProgress.run_id,
    RunNodeResult: RunNodeResult.run_id,
    RunTurn: RunTurn.run_id,
    RunToolCall: RunToolCall.run_id,
    RunCommand: RunCommand.run_id,
}
_LOOKS = [ToolPolicy(server, tool, "read", "reusable") for server in ("mcp-a", "mcp-b") for tool in ("look", "find")]
READS = Tools(_LOOKS)


def _acts(tool: str, **action: Any) -> ToolPolicy:
    promises = {"account": "bank-1", "refusals": frozenset({"limit_exceeded"})} | action
    return ToolPolicy("bank", tool, "side_effect", "single_use", Action(operation=tool, lookup="status", reference="number", **promises))


def banking(*, reads: bool = False, approvals: Approvals | None = None, **changes: Any) -> Tools:
    """What the bank of ``run_outside`` promises. ``changes`` belong to the declaration of ``pay``, which can also claim to read."""
    pay = ToolPolicy("bank", "pay", "read", "reusable") if reads else _acts("pay", **{"key": ("order",)} | changes)
    return Tools([*_LOOKS, pay, _acts("settle", key=("order",), idempotent=timedelta(hours=1)), _acts("note", key_argument="request")], approvals)


BANK = {"bank": ("pay", "settle", "note"), "mcp-a": ("look",)}


def small() -> dict[str, Any]:
    """The pilot admits only graphs that begin with a form. Two messages make one answer."""
    dsl = dag_dsl({"begin": [FORM], FORM: [COUNT], COUNT: [SAY], SAY: [END], END: []})
    nodes = dsl["components"]
    nodes[FORM]["obj"]["params"]["inputs"] = {"name": {"type": "line", "name": "Private field"}}
    nodes[SAY]["obj"]["params"]["content"] = ["hello {sys.query} "]
    nodes[END]["obj"]["params"]["content"] = [f"{{{FORM}@name}}{{env.count}}"]
    return dsl


def working(tools: dict[str, tuple[str, ...]] | None = None, /, **changes: Any) -> dict[str, Any]:
    """A form, an Agent whose question is the whole input, and its answer."""
    dsl = dag_dsl({"begin": [FORM], FORM: [AGENT], AGENT: [END], END: []})
    nodes = dsl["components"]
    nodes[FORM]["obj"]["params"]["inputs"] = {"name": {"type": "line", "name": "Private field"}}
    nodes[AGENT]["obj"]["params"] = agent_params(tools, **changes)
    nodes[END]["obj"]["params"]["content"] = [f"answer: {{{AGENT}@content}}"]
    return dsl


@dataclass(frozen=True)
class Place:
    """What another process needs to take part."""

    url: str = field(repr=False)
    generation: str
    name: str = "run-bench"

    def engine(self) -> AsyncEngine:
        # The driver's own limit. A test that hangs must fail in time.
        connect = {"application_name": self.name, "connect_timeout": 10}
        return create_async_engine(self.url, hide_parameters=True, connect_args=connect)


class Bench:
    def __init__(self, engine: sa.Engine, runner: asyncio.Runner, generation: str | None = None) -> None:
        self.engine = engine
        self.tools = READS
        self._runner = runner
        self.owner = uuid4().hex
        self.place = Place(engine.url.render_as_string(hide_password=False), generation or "bench-" + uuid4().hex[:10])
        self.person = {"source": "web_session", "user_id": self.owner}
        self._pool = self.place.engine()
        self._sessions: Sessions = async_sessionmaker(self._pool, expire_on_commit=False, autoflush=False)
        with Session(engine) as db, db.begin():
            now = db.execute(sa.select(sa.func.clock_timestamp(type_=sa.DateTime(timezone=True)))).scalar_one()
            if generation is None:
                db.add(RunIssuer(id=1, generation=self.generation, mode="open", open_day=(now - timedelta(days=1)).date(), retain_until=now))
            db.add(User(id=self.owner, nickname="Same", email=self.owner + "@test.invalid", access_token=uuid4().hex, is_authenticated=True, is_active=True, is_anonymous=False, status="1"))
            db.add(Tenant(id=self.owner, name=self.owner, parser_ids="naive", llm_id="none", embd_id="none", asr_id="none", img2txt_id="none", status="1"))
            db.flush()
            db.add(UserTenant(id=uuid4().hex, user_id=self.owner, tenant_id=self.owner, invited_by=self.owner, role="owner", status="1"))

    def hosted(self, call: Callable[[Sessions], Awaitable[T]]) -> T:
        async def invoke() -> T:
            return await call(self._sessions)

        return self._runner.run(invoke())

    def host(self, call: Callable[[AsyncSession], Awaitable[T]]) -> T:
        """One transaction of its own."""

        async def invoke(sessions: Sessions) -> T:
            async with sessions() as db, db.begin():
                return await call(db)

        return self.hosted(invoke)

    def close(self) -> None:
        self._runner.run(self._pool.dispose())

    @contextmanager
    def neighbour(self) -> Iterator[Bench]:
        """Another tenant in the same control plane."""
        value = Bench(self.engine, self._runner, self.generation)
        try:
            yield value
        finally:
            value.close()

    @property
    def generation(self) -> str:
        return self.place.generation

    @property
    def access(self) -> Access:
        return background_access(self.person)

    def canvas(self, dsl: dict[str, Any]) -> dict[str, Any]:
        """A published graph. Every ``start`` of it is a conversation of its own."""
        agent, version = uuid4().hex, uuid4().hex
        with Session(self.engine) as db, db.begin():
            db.add(UserCanvas(id=agent, user_id=self.owner, title=f"Bench {agent}", permission="me", release=True, dsl=dsl))
            db.add(UserCanvasVersion(id=version, user_canvas_id=agent, dsl=dsl, release=True, title="Frozen"))
        return {"type": "multirag.canvas", "id": agent, "mode": "published", "revision": version}

    async def creating(self, db: AsyncSession, target: dict[str, Any], text: str = PRIVATE, revision: int = 0) -> str:
        """What the create command does after it has checked its key."""
        await ledger.authority(db, self.generation, lock=True)
        goal = CanvasTarget.model_validate(target)
        source = await source_for(db, self.access, goal, lock=True, new_history=uuid4().hex)
        payload = {"protocol": "forms-v1", "input": {"parts": [{"type": "text", "text": text}]}}
        return (await admission.create(db, self.access, source, goal, revision, payload, admission.Offer(self.tools))).id

    def start(self, target: dict[str, Any], text: str = PRIVATE, revision: int = 0) -> str:
        return self.host(lambda db: self.creating(db, target, text, revision))

    def answer(self, run_id: str, response: dict[str, dict[str, Any]]) -> None:
        self.host(lambda db: self.answering(db, run_id, response))

    async def answering(self, db: AsyncSession, run_id: str, response: dict[str, dict[str, Any]]) -> None:
        """What the interaction command does after it has checked its key."""
        await ledger.authority(db, self.generation, lock=True)
        run, source = await existing(db, self.access, run_id, "interaction", lock=True)
        wait = await ledger.last_wait(db, run, lock=False)
        assert wait is not None
        await ledger.submit(db, run, source, SubmitInteraction(interaction_id=wait.id, revision=wait.revision, response=response))

    def execution(self, sessions: Sessions, held: Held, tools: Tools | None = None) -> Execution:
        return Execution(sessions, self.access, self.generation, held, self.tools if tools is None else tools)

    def execute(self, held: Held) -> str:
        return self.hosted(lambda sessions: advance(sessions, self.access, self.generation, held, tools=self.tools))

    def ready(self, target: dict[str, Any], text: str = PRIVATE) -> str:
        """A small Run whose form has been answered."""
        held = self.take(self.start(target, text))
        assert self.execute(held) == "waiting_input"
        self.answer(held.run_id, FILLED)
        return held.run_id

    def through(self, target: dict[str, Any]) -> Held:
        """A small Run whose graph has reached its end. Only the public end is missing."""
        held = self.take(self.ready(target))
        assert self.execute(held) == "finished"
        return held

    async def cancelling(self, db: AsyncSession, run_id: str) -> RunState:
        """What the cancel command does after it has checked its key."""
        await ledger.authority(db, self.generation, lock=True)
        run, _ = await existing(db, self.access, run_id, "read", lock=True)
        return (await ledger.cancel(db, run, self.access.actor_ref, "user_requested", None))[1]

    def serve(self, servers: dict[str, str]) -> None:
        serve(self.engine, self.owner, servers)

    def cut_off(self, run_id: str) -> None:
        """The time to wait for evidence is over. Only the stored deadline moves, never a clock."""
        self.update(Run, Run.id == run_id, Run.cancel_cutoff.is_not(None), cancel_at=Run.cancel_at - timedelta(seconds=30), cancel_cutoff=Run.cancel_cutoff - timedelta(seconds=30))

    def cancel(self, run_id: str) -> str:
        return str(self.host(lambda db: self.cancelling(db, run_id)).status)

    def candidate(self, run_id: str) -> Candidate:
        found = [one for one in self.host(lambda db: candidates(db, self.generation, limit=1000)) if one.run_id == run_id]
        assert len(found) == 1, "The Run cannot be claimed"
        return found[0]

    def take(self, run_id: str, *, owner: str = "bench", lease: timedelta = timedelta(minutes=5)) -> Held:
        candidate = self.candidate(run_id)
        held = self.host(lambda db: take(db, self.access, self.generation, candidate, owner=owner, lease=lease))
        assert held is not None
        return held

    async def overlap(self, sessions: Sessions, first: Step, second: Step) -> tuple[Any, Any]:
        """Start the second transaction while the first still holds its locks, then commit the first."""

        async def attempt() -> Any:
            try:
                async with sessions() as db, db.begin():
                    return await second(db)
            except Refused as refusal:
                return refusal.code

        async with sessions() as db, db.begin():
            one = await first(db)
            other = asyncio.create_task(attempt())
            await self.blocked(other)
        return one, await other

    async def blocked(self, task: asyncio.Task[Any]) -> bool:
        """Wait until PostgreSQL itself holds this task back. False if it has ended instead."""
        query = sa.text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND application_name = :name AND cardinality(pg_blocking_pids(pid)) > 0")
        for _ in range(400):
            if task.done():
                return False
            with self.engine.connect() as reader:
                if reader.scalar(query, {"name": self.place.name}):
                    return True
            await asyncio.sleep(0.01)
        raise AssertionError("The second transaction neither waited nor ended")

    def expire(self, run_id: str) -> None:
        """The holder did not renew. Only the stored deadline moves, never a clock."""
        with self.engine.begin() as db:
            db.execute(sa.update(RunLease).where(RunLease.run_id == run_id, RunLease.until.is_not(None)).values(until=sa.func.clock_timestamp()))

    def update(self, model: Any, *where: Any, **values: Any) -> None:
        with self.engine.begin() as db:
            db.execute(sa.update(model).where(*where).values(**values))

    def run(self, run_id: str) -> Run:
        with Session(self.engine, expire_on_commit=False) as reader:
            return reader.get_one(Run, run_id)

    def lease(self, run_id: str) -> RunLease:
        with Session(self.engine, expire_on_commit=False) as reader:
            return reader.get_one(RunLease, run_id)

    def rows(self, run_id: str) -> dict[str, list[Any]]:
        """Every committed fact about one Run, for exact comparison only."""
        with self.engine.connect() as reader:
            reader.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            found = {
                model.__tablename__: [tuple(row) for row in reader.execute(sa.select(model.__table__).where(column == run_id).order_by(*model.__table__.primary_key))]
                for model, column in _BY_RUN.items()
            }
            for model in (RunPermit, RunReceipt):
                query = sa.select(model.__table__).join(RunCommand, RunCommand.id == model.command_id).where(RunCommand.run_id == run_id)
                found[model.__tablename__] = [tuple(row) for row in reader.execute(query.order_by(*model.__table__.primary_key))]
            sends = sa.select(RunSend.__table__).join(RunPermit, RunPermit.id == RunSend.permit_id).join(RunCommand, RunCommand.id == RunPermit.command_id).where(RunCommand.run_id == run_id)
            found["sends"] = [tuple(row) for row in reader.execute(sends.order_by(*RunSend.__table__.primary_key))]
            outbox = sa.select(RunOutbox.__table__).join(RunEvent, RunEvent.id == RunOutbox.event_id).where(RunEvent.run_id == run_id).order_by(RunEvent.seq, RunOutbox.topic)
            scope = sa.select(CanvasScope.__table__).join(Run, Run.scope_id == CanvasScope.id).where(Run.id == run_id)
            return found | {"outbox": [tuple(row) for row in reader.execute(outbox)], "scope": [tuple(row) for row in reader.execute(scope)]}

    def proof(self, run_id: str) -> dict[str, Any]:
        return proof(self.engine, run_id)


def serve(engine: sa.Engine, owner: str, servers: dict[str, str]) -> None:
    """Configure these MCP servers for whoever reads them from the database."""
    with Session(engine) as db, db.begin():
        for key, url in servers.items():
            db.merge(MCPServer(id=key, name=key, tenant_id=owner, url=url, server_type=MCPServerType.STREAMABLE_HTTP.value, variables={}, headers={}))


def proof(engine: sa.Engine, run_id: str) -> dict[str, Any]:
    """Check everything that must always hold and return the facts worth comparing."""
    with Session(engine) as reader:
        reader.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        run, lease = reader.get_one(Run, run_id), reader.get_one(RunLease, run_id)
        scope = reader.get_one(CanvasScope, run.scope_id)
        events = list(reader.scalars(sa.select(RunEvent).where(RunEvent.run_id == run_id).order_by(RunEvent.seq)))
        sent = reader.execute(
            sa.select(RunEvent.seq, RunOutbox.topic).join(RunOutbox, RunOutbox.event_id == RunEvent.id).where(RunEvent.run_id == run_id).order_by(RunEvent.seq, RunOutbox.topic)
        ).all()
        projection = None
        for event in events:
            projection = apply_run_event(projection, ledger.event_envelope(run, event))
        assert projection and projection.lifecycle == ledger.lifecycle(run) and projection.last_event_seq == run.last_seq
        assert [seq for seq, topic in sent if topic == "event"] == [event.seq for event in events]
        kinds = [event.kind for event in events]
        ends = [kind for kind in kinds if kind in {"run.completed", "run.failed", "run.interrupted", "run.cancelled"}]
        assert len(ends) == int(run.terminal_at is not None)
        assert (run.fence % 2 == 1) == (run.status == "running")
        # Whoever asks a receiver about a cancelled Run has a turn as well.
        assert run.status in ("running", "cancel_requested") or (lease.until is None and lease.owner is None), "A lease outlived its execution"
        answers = [event.data["parts"][0]["text"] for event in events if event.kind == "message.snapshot"]
        assert len(answers) == int(run.status == "completed") == scope.history_revision
        states = set(reader.scalars(sa.select(RunCommand.state).where(RunCommand.run_id == run_id)))
        assert run.terminal_at is None or "open" not in states
        # An outcome that nobody knows is never hidden behind another end.
        assert "unknown" not in states or (run.status, events[-1].data.get("code")) == ("interrupted", "outcome_unknown")
        if answers:
            assert events[-1].data == {"snapshot_seq": events[-2].seq} and kinds[-2:] == ["message.snapshot", "run.completed"]
        return {
            "status": run.status,
            "fence": run.fence,
            "events": kinds,
            "answer": answers[0] if answers else None,
            "code": events[-1].data.get("code"),
            "reason": run.cancel_reason,
            "takeovers": lease.takeovers,
            "step": reader.scalar(sa.select(RunProgress.step).where(RunProgress.run_id == run_id)),
        }


@contextmanager
def bench(evidence: Path) -> Iterator[Bench]:
    # Async psycopg cannot run on the Proactor loop.
    with light_process(), scratch_database(evidence) as engine, asyncio.Runner(loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None) as runner:
        value = Bench(engine, runner)
        try:
            yield value
        finally:
            value.close()
