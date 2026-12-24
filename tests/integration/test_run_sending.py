"""An action outside, counted in PostgreSQL, on the wire, at the bank and by what the bank did."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.canvas import Graph
from agent.progress import CallResult, OutcomeUnknown, ProgressError, ToolRequest, ToolTarget
from api.db.db_models import User, UserCanvasVersion
from api.db.run_models import RunCommand, RunPermit, RunReceipt, RunSend, RunToolCall, RunTurn
from api.run_platform import sending
from api.run_platform.commands import Refused
from api.run_platform.endings import finish
from api.run_platform.execution import Sessions
from api.run_platform.lease import Held, candidates, interrupt, take
from api.run_platform.preflight import GraphRefused
from api.run_platform.progress import advance
from api.run_platform.sending import Finding, Sending
from api.run_platform.tools import Tools
from api.run_platform.turns import TurnJournal
from common.constants import MCPServerType
from core.utils.redis_conn import REDIS_CONN
from tests.compat.mcp.loopback_transport import fixture_destinations
from tests.support.agent_turns import AGENT, configured_agent
from tests.support.run_bench import BANK, Bench, banking, bench, working
from tests.support.run_outside import Outside, outside, question
from tests.support.run_wire import Fault, Wire, wire

pytestmark = pytest.mark.integration

LAPS = 20
Call = tuple[str, dict[str, Any]]


@dataclass
class Lab:
    b: Bench
    world: Outside
    wire: Wire
    target: dict[str, Any]

    def ready(self, *plan: list[Call]) -> str:
        return self.b.ready(self.target, question(*plan))

    def take(self, run_id: str) -> Held:
        return self.b.take(run_id, owner=uuid4().hex[:8])

    def start(self, *plan: list[Call]) -> Held:
        return self.take(self.ready(*plan))

    def execute(self, held: Held) -> str:
        """The result of one executor. Its own end is part of the test."""
        try:
            return self.b.execute(held)
        except (ProgressError, Refused, GraphRefused) as error:
            return type(error).__name__

    def heir(self, run_id: str) -> Held:
        self.b.expire(run_id)
        return self.take(run_id)

    def counts(self, key: str) -> tuple[int, int, int, int]:
        """Permits, requests on the wire, requests at the bank, and effects."""
        with self.b.engine.connect() as reader:
            permits = reader.scalar(sa.select(sa.func.count()).select_from(RunPermit).where(RunPermit.command_id.in_(self.keys(key)))) or 0
        received, effects = (sum(record.get("key") == key for record in self.world.records(file)) for file in ("received", "effects"))
        return permits, self.wire.sent(key), received, effects

    def keys(self, key: str) -> set[str]:
        """The commands whose turn names this document."""
        with self.b.engine.connect() as reader:
            same = [getattr(RunTurn, name) == getattr(RunToolCall, name) for name in ("run_id", "step", "node_id", "turn")]
            rows = reader.execute(sa.select(RunToolCall.command_id, RunToolCall.slot, RunTurn.document).join(RunTurn, sa.and_(*same)).where(RunToolCall.command_id.is_not(None)))
            return {row.command_id for row in rows if key in (row.command_id, json.loads(json.loads(row.document)["calls"][row.slot]["arguments"]).get("order"))}

    def commands(self, *run_ids: str) -> list[Any]:
        query = sa.select(RunCommand.__table__).order_by(RunCommand.created_at)
        with self.b.engine.connect() as reader:
            return list(reader.execute(query.where(RunCommand.run_id.in_(run_ids)) if run_ids else query))

    def told(self, run_id: str) -> dict[tuple[int, int], CallResult]:
        """What the model reads after each call."""
        with self.b.engine.connect() as reader:
            rows = reader.execute(sa.select(RunToolCall.turn, RunToolCall.slot, RunToolCall.document).where(RunToolCall.run_id == run_id, RunToolCall.document.is_not(None)))
            return {(row.turn, row.slot): CallResult.of(json.loads(row.document)) for row in rows}

    def receipts(self, run_id: str) -> list[tuple[str, str, str | None]]:
        with self.b.engine.connect() as reader:
            rows = reader.execute(sa.select(RunReceipt.source, RunReceipt.verdict, RunReceipt.reference).join(RunCommand).where(RunCommand.run_id == run_id).order_by(RunReceipt.observed_at))
            return [tuple(row) for row in rows]

    def sends(self, run_id: str) -> list[tuple[int, str | None]]:
        with self.b.engine.connect() as reader:
            rows = reader.execute(sa.select(RunSend.attempt, RunSend.outcome).join(RunPermit).join(RunCommand).where(RunCommand.run_id == run_id).order_by(RunSend.attempt))
            return [tuple(row) for row in rows]

    def looked(self, key: str) -> int:
        return sum(record["key"] == key for record in self.world.records("looked"))

    def end(self, run_id: str) -> tuple[str, str | None]:
        proof = self.b.proof(run_id)
        return proof["status"], proof["code"]


@pytest.fixture(scope="module")
def shared(tmp_path_factory: pytest.TempPathFactory, postgres_service: None) -> Iterator[Lab]:
    folder = tmp_path_factory.mktemp("sending")
    with bench(folder) as b, outside(folder / "outside") as world, wire(world.servers["bank"]) as line:
        b.tools = banking()
        yield Lab(b, world, line, b.canvas(working(BANK)))


@pytest.fixture(autouse=True)
def connected(shared: Lab, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The model, the servers and the sessions are real. Only their addresses are given."""
    monkeypatch.setattr(Graph, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    monkeypatch.setattr(sending, "RECONCILE", 4.0)
    urls = shared.world.servers | {"bank": shared.wire.url}
    configured_agent(monkeypatch.setattr, shared.world.model, lambda key: SimpleNamespace(id=key, name=key, url=urls[key], server_type=MCPServerType.STREAMABLE_HTTP, headers={}, variables={}))
    with fixture_destinations([*urls.values()]):
        yield
    shared.b.tools = banking()


def number(kind: str = "A") -> str:
    return f"{kind}-{uuid4().hex[:12]}"


def pay(order: str, amount: int = 100, tool: str = "pay") -> Call:
    return tool, {"order": order, "amount": amount}


class Lost(Exception):
    """The process ended here."""


def losing(patch: pytest.MonkeyPatch, owner: type, method: str, *, done: bool, first: Callable[[], None] = lambda: None) -> None:
    """End the process around this step. Everything behind it never happens."""
    original = getattr(owner, method)

    async def step(self: Any, *args: Any, **kwargs: Any) -> Any:
        if done:
            await original(self, *args, **kwargs)
        first()
        raise Lost

    patch.setattr(owner, method, step)


def test_every_action_is_carried_out_once_and_told_to_the_model(shared: Lab) -> None:
    one, two = number(), number()
    held = shared.start([pay(one), ("look", {"n": 1}), pay(two, tool="settle"), ("note", {"text": "x"})], [pay(number("refused"))])
    assert shared.execute(held) == "finished"
    rows, told = shared.commands(held.run_id), shared.told(held.run_id)
    assert sorted(row.state for row in rows) == ["applied"] * 3 + ["not_applied"]
    noted = next(row.id for row in rows if shared.wire.sent(row.id))
    assert [shared.counts(key) for key in (one, two, noted)] == [(1, 1, 1, 1)] * 3
    # The model reads the answer of the bank itself, and the ledger keeps its number.
    effects = {record["key"]: record["number"] for record in shared.world.records("effects")}
    assert all(effects[key] in told[0, slot].text for key, slot in ((one, 0), (two, 2), (noted, 3))) and "limit_exceeded" in told[1, 0].text
    assert {reference for _, _, reference in shared.receipts(held.run_id)} == {effects[one], effects[two], effects[noted], None}


# What happens on the wire, then the counts, the state of the command, and how the Run goes on.
WIRE: dict[str, tuple[str, Fault, tuple[int, int, int, int], str, str]] = {
    "lost": ("A", "lost", (1, 1, 0, 0), "unknown", "OutcomeUnknown"),
    "unanswered": ("A", "unanswered", (1, 1, 1, 1), "applied", "finished"),
    "found late": ("late", "unanswered", (1, 1, 1, 1), "applied", "finished"),
    "done late": ("slow", "dropped", (1, 1, 1, 1), "applied", "finished"),
    "never found": ("hidden", "unanswered", (1, 1, 1, 1), "unknown", "OutcomeUnknown"),
    "server error": ("A", "503", (1, 1, 0, 0), "unknown", "OutcomeUnknown"),
    "session gone": ("A", "404", (1, 1, 0, 0), "unknown", "OutcomeUnknown"),
    "not signed in": ("A", "401", (1, 1, 0, 0), "not_applied", "finished"),
    "not allowed": ("A", "403", (1, 1, 0, 0), "not_applied", "finished"),
}


@pytest.mark.parametrize("case", WIRE)
def test_a_lost_answer_never_causes_another_request(shared: Lab, case: str) -> None:
    kind, fault, counts, state, result = WIRE[case]
    order = number(kind)
    shared.wire.fail(order, fault)
    held = shared.start([pay(order)])
    assert shared.execute(held) == result
    assert shared.counts(order) == counts and shared.sends(held.run_id) == [(1, {"applied": "unknown", "unknown": "unknown", "not_applied": "refused"}[state])]
    command = shared.commands(held.run_id)[0]
    assert command.state == (state if result == "finished" else "open")
    if state == "not_applied":
        told = shared.told(held.run_id)[0, 0]
        assert told.kind == "error" and "Nothing was changed" in told.text and shared.looked(order) == 0
        # The number is free again, for a command of its own.
        again = shared.start([pay(order)])
        assert shared.execute(again) == "finished" and shared.counts(order)[2:] == (1, 1)
    elif state == "applied":
        assert shared.receipts(held.run_id)[0][:2] == ("lookup", "applied") and "carried out" in shared.told(held.run_id)[0, 0].text
        assert shared.looked(order) == 1 if kind == "A" else shared.looked(order) >= 3
    else:
        assert shared.told(held.run_id) == {} and shared.looked(order) >= 2


def test_an_answer_without_a_number_is_looked_up(shared: Lab) -> None:
    order = number("mute")
    held = shared.start([pay(order)])
    assert shared.execute(held) == "finished" and shared.counts(order) == (1, 1, 1, 1)
    assert [receipt[:2] for receipt in shared.receipts(held.run_id)] == [("lookup", "applied")]


def test_a_connection_that_never_came_about_frees_the_number(shared: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    order, permit = number(), Sending._permit

    async def unplugged(self: Sending, arguments: dict[str, Any]) -> dict[str, Any]:
        allowed = await permit(self, arguments)
        await asyncio.to_thread(shared.wire.down)
        return allowed

    held = shared.start([pay(order)])
    with monkeypatch.context() as patch:
        patch.setattr(Sending, "_permit", unplugged)
        try:
            assert shared.execute(held) == "finished"
        finally:
            shared.wire.up()
    assert shared.counts(order) == (1, 0, 0, 0) and shared.sends(held.run_id) == [(1, "not_sent")] and shared.receipts(held.run_id) == []
    assert "could not be reached" in shared.told(held.run_id)[0, 0].text and shared.commands(held.run_id)[0].state == "not_applied"
    assert shared.execute(shared.start([pay(order)])) == "finished" and shared.counts(order) == (2, 1, 1, 1)


def test_a_server_that_is_away_costs_no_permit(shared: Lab) -> None:
    order = number()
    held = shared.start([pay(order)])
    shared.wire.down()
    try:
        assert shared.execute(held) == "finished"
    finally:
        shared.wire.up()
    assert shared.counts(order) == (0, 0, 0, 0) and shared.commands(held.run_id)[0].state == "withdrawn"
    assert "Nothing was sent" in shared.told(held.run_id)[0, 0].text


# Where the process ends, and the counts and the result after another one has taken over.
CRASHES: dict[str, tuple[type, str, bool, tuple[int, int, int, int], str]] = {
    "before the permit": (Sending, "_permit", False, (1, 1, 1, 1), "finished"),
    "with a permit": (Sending, "_permit", True, (1, 0, 0, 0), "OutcomeUnknown"),
    "with the answer": (Sending, "_conclude", False, (1, 1, 1, 1), "finished"),
    "with the receipt": (Sending, "_conclude", True, (1, 1, 1, 1), "finished"),
}


@pytest.mark.parametrize("point", CRASHES)
def test_a_crash_is_never_repaired_by_sending_again(shared: Lab, monkeypatch: pytest.MonkeyPatch, point: str) -> None:
    owner, method, done, counts, result = CRASHES[point]
    order = number()
    held = shared.start([pay(order)])
    with monkeypatch.context() as patch:
        losing(patch, owner, method, done=done)
        assert shared.execute(held) == "ProgressError"
    known = shared.told(held.run_id)
    assert bool(known) == (point == "with the receipt")
    assert shared.execute(shared.heir(held.run_id)) == result and shared.counts(order) == counts
    assert shared.looked(order) == 0 if point in ("before the permit", "with the receipt") else shared.looked(order) > 0
    assert known.items() <= shared.told(held.run_id).items()


def test_the_same_request_is_repeated_only_where_that_was_promised(shared: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    order = number("hidden")
    shared.wire.fail(order, "unanswered", "lost")
    held = shared.start([pay(order, tool="settle")])
    assert shared.execute(held) == "finished" and shared.counts(order) == (1, 3, 2, 1)
    assert shared.sends(held.run_id) == [(1, "unknown"), (2, "unknown"), (3, "applied")]
    # Every request was the same, under the same permit.
    assert len({json.dumps(record, sort_keys=True) for record in shared.wire.left if record["key"] == order}) == 1
    # Three requests are the limit, whoever makes them.
    order = number("hidden")
    shared.wire.fail(order, "lost", "lost", "lost")
    held = shared.start([pay(order, tool="settle")])
    monkeypatch.setattr(sending, "RECONCILE", 6.0)
    assert shared.execute(held) == "OutcomeUnknown" and shared.counts(order) == (1, 3, 0, 0)
    assert shared.execute(shared.heir(held.run_id)) == "OutcomeUnknown" and shared.counts(order) == (1, 3, 0, 0)


@pytest.mark.parametrize("end", ["promise", "refusal", "cancelled", "withdrawn"])
def test_nothing_is_repeated_after_a_promise_or_a_right_has_ended(shared: Lab, monkeypatch: pytest.MonkeyPatch, end: str) -> None:
    order = number("hidden")
    shared.wire.fail(order, "unanswered")
    held = shared.start([pay(order, tool="settle")])
    ask, version = Sending._ask, shared.target["revision"]

    async def asked(self: Sending, arguments: dict[str, Any]) -> dict[str, Any]:
        """Right after the first question, before a request could be repeated."""
        if end == "promise":
            shared.b.update(RunPermit, RunPermit.id == self._permit_id, issued_at=RunPermit.issued_at - timedelta(hours=2), send_before=RunPermit.send_before - timedelta(hours=2))
        elif end == "cancelled":
            async with self._execution.sessions() as db, db.begin():
                assert (await shared.b.cancelling(db, held.run_id)).status == "cancel_requested"
        elif end == "withdrawn":
            shared.b.update(UserCanvasVersion, UserCanvasVersion.id == version, release=False)
        return await ask(self, arguments)

    monkeypatch.setattr(Sending, "_ask", asked)
    if end == "refusal":
        # A second answer may not deny the first one, unless it was declared as a refusal.
        shared.wire.fail(order, "403")
    try:
        result = shared.execute(held)
    finally:
        shared.b.update(UserCanvasVersion, UserCanvasVersion.id == version, release=True)
    expected = {"promise": (1, 1, 1, 1), "refusal": (1, 3, 2, 1), "cancelled": (1, 1, 1, 1), "withdrawn": (1, 1, 1, 1)}[end]
    assert shared.counts(order) == expected and result == {"promise": "OutcomeUnknown", "refusal": "finished"}.get(end, "ProgressError"), result


@pytest.fixture
def restored(shared: Lab) -> Iterator[None]:
    yield
    shared.b.update(User, User.id == shared.b.owner, is_active=True)
    shared.b.update(UserCanvasVersion, UserCanvasVersion.id == shared.target["revision"], release=True)


@pytest.mark.parametrize("change", ["disabled", "withdrawn", "other arguments", "lease"])
def test_whoever_may_not_act_any_more_gets_no_permit(shared: Lab, restored: None, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    order, permit = number(), Sending._permit
    held = shared.start([pay(order)])

    async def later(self: Sending, arguments: dict[str, Any]) -> dict[str, Any]:
        if change == "disabled":
            shared.b.update(User, User.id == shared.b.owner, is_active=False)
        elif change == "withdrawn":
            shared.b.update(UserCanvasVersion, UserCanvasVersion.id == shared.target["revision"], release=False)
        elif change == "lease":
            shared.b.expire(held.run_id)
        else:
            arguments = arguments | {"amount": 120}
        return await permit(self, arguments)

    monkeypatch.setattr(Sending, "_permit", later)
    assert shared.execute(held) == ("ProgressUnreadable" if change == "other arguments" else "ProgressError")
    assert shared.counts(order) == (0, 0, 0, 0) and shared.told(held.run_id) == {} and shared.commands(held.run_id)[0].state == "open"


@pytest.mark.parametrize("change", ["account", "promise", "undeclared", "read"])
def test_a_new_declaration_does_not_cover_an_old_command(shared: Lab, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    order = number()
    held = shared.start([pay(order)])
    with monkeypatch.context() as patch:
        losing(patch, TurnJournal, "turn", done=True)
        assert shared.execute(held) == "ProgressError"
    # The next process was started with another declaration.
    shared.b.tools = {"account": banking(account="bank-2"), "promise": banking(idempotent=timedelta(hours=1)), "undeclared": Tools(), "read": banking(reads=True)}[change]
    result = shared.execute(shared.heir(held.run_id))
    assert shared.counts(order) == (0, 0, 0, 0)
    if change in ("account", "promise"):
        assert result == "finished" and shared.commands(held.run_id)[0].state == "withdrawn"
        assert "declaration of this tool has changed" in shared.told(held.run_id)[0, 0].text
    else:
        assert result == ("GraphRefused" if change == "undeclared" else "ToolChanged")


class Deaf(AsyncSession):
    """Commits, and does not hear the answer when it is told to."""

    armed = False

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[Any]:  # type: ignore[override]
        async with super().begin() as transaction:
            yield transaction
        if Deaf.armed:
            Deaf.armed = False
            raise OperationalError("COMMIT", None, Exception("connection lost"))


@pytest.mark.parametrize("method", ["_permit", "_conclude", "_withdraw"])
def test_a_commit_without_an_answer_counts_once(shared: Lab, monkeypatch: pytest.MonkeyPatch, method: str) -> None:
    order, original = number(), getattr(Sending, method)
    held = shared.start([pay(order)])

    async def deaf(self: Sending, *args: Any, **kwargs: Any) -> Any:
        Deaf.armed = True
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(Sending, method, deaf)
    monkeypatch.setattr(shared.b, "_sessions", async_sessionmaker(shared.b._pool, class_=Deaf, expire_on_commit=False, autoflush=False))
    if method == "_withdraw":
        shared.wire.down()
    try:
        assert shared.execute(held) == "finished" and not Deaf.armed
    finally:
        if method == "_withdraw":
            shared.wire.up()
    assert shared.counts(order) == ((0, 0, 0, 0) if method == "_withdraw" else (1, 1, 1, 1)) and len(shared.told(held.run_id)) == 1


@pytest.mark.parametrize("table", ["t_ai_run_permits", "t_ai_run_sends", "t_ai_run_receipts"])
def test_what_cannot_be_written_down_does_not_leave(shared: Lab, table: str) -> None:
    order = number()
    held = shared.start([pay(order)])
    with shared.b.engine.begin() as db:
        db.exec_driver_sql("CREATE OR REPLACE FUNCTION usr_ai.refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'refused'; END $$")
        db.exec_driver_sql(f"CREATE TRIGGER refuse BEFORE INSERT ON usr_ai.{table} FOR EACH ROW EXECUTE FUNCTION usr_ai.refuse()")
    try:
        assert shared.execute(held) not in ("finished", "OutcomeUnknown")
    finally:
        with shared.b.engine.begin() as db:
            db.exec_driver_sql(f"DROP TRIGGER refuse ON usr_ai.{table}")
    assert shared.counts(order) == ((1, 1, 1, 1) if table.endswith("receipts") else (0, 0, 0, 0)) and shared.told(held.run_id) == {}
    assert shared.execute(shared.heir(held.run_id)) == "finished" and shared.counts(order) == (1, 1, 1, 1)


def test_an_old_executor_that_wakes_up_adds_evidence_and_nothing_else(shared: Lab) -> None:
    """Its answer is held back until another process has found out by asking."""
    order = number()
    shared.wire.fail(order, "held")
    held = shared.start([pay(order)])

    async def both(sessions: Sessions) -> tuple[str, Any]:
        def executor(holder: Held) -> asyncio.Task[str]:
            return asyncio.create_task(advance(sessions, shared.b.access, shared.b.generation, holder, tools=shared.b.tools))

        old = executor(held)
        await shared.wire.arrived(order)
        shared.b.expire(held.run_id)
        async with sessions() as db, db.begin():
            candidate = next(one for one in await candidates(db, shared.b.generation, limit=1000) if one.run_id == held.run_id)
            heir = await take(db, shared.b.access, shared.b.generation, candidate, owner="next", lease=timedelta(minutes=5))
        assert heir is not None
        result = await executor(heir)
        before = shared.b.rows(held.run_id)
        shared.wire.release()
        with pytest.raises(ProgressError):
            await old
        return result, before

    result, before = shared.b.hosted(both)
    after = shared.b.rows(held.run_id)
    assert result == "finished" and shared.counts(order) == (1, 1, 1, 1)
    assert {receipt[:2] for receipt in shared.receipts(held.run_id)} == {("lookup", "applied"), ("response", "applied")} and len({receipt[2] for receipt in shared.receipts(held.run_id)}) == 1
    assert {name for name in after if after[name] != before[name]} == {"t_ai_run_receipts", "sends"}


def test_a_cancelled_run_keeps_what_it_has_sent_and_starts_nothing_else(shared: Lab) -> None:
    order, second = number(), number()
    shared.wire.fail(order, "held")
    held = shared.start([pay(order)], [pay(second)])

    async def cancelled(sessions: Sessions) -> None:
        running = asyncio.create_task(advance(sessions, shared.b.access, shared.b.generation, held, tools=shared.b.tools))
        await shared.wire.arrived(order)
        async with sessions() as db, db.begin():
            assert (await shared.b.cancelling(db, held.run_id)).status == "cancel_requested"
        async with sessions() as db, db.begin():
            # Asking twice changes nothing.
            assert (await shared.b.cancelling(db, held.run_id)).status == "cancel_requested"
        shared.wire.release()
        with pytest.raises(ProgressError):
            await running

    shared.b.hosted(cancelled)
    proof = shared.b.proof(held.run_id)
    assert (proof["status"], proof["events"][-1]) == ("cancel_requested", "run.cancel_requested") and proof["events"].count("run.cancel_requested") == 1
    assert shared.counts(order) == (1, 1, 1, 1) and shared.receipts(held.run_id)[0][:2] == ("response", "applied") and shared.told(held.run_id) == {}
    assert shared.counts(second) == (0, 0, 0, 0) and len(shared.commands(held.run_id)) == 1


def request(step: int, order: str) -> ToolRequest:
    return ToolRequest(step, AGENT, 0, 0, ToolTarget("bank", "pay", SimpleNamespace(obeys_send_gate=True)), {"order": order, "amount": 1}, None, lambda result: json.dumps(result.fields()))


async def never() -> CallResult:
    raise AssertionError("Nothing may be sent here")


@dataclass
class Registered:
    """A Run whose first action is registered and waits for its permit."""

    lab: Lab
    order: str
    held: Held
    command: str

    def sending(self, sessions: Sessions) -> Sending:
        execution = self.lab.b.execution(sessions, self.held)
        ask = request(self.lab.b.proof(self.held.run_id)["step"], self.order)
        policy = execution.policy(ask)
        assert policy is not None
        return Sending(execution, ask, policy, self.command, never)

    @property
    def arguments(self) -> dict[str, Any]:
        return {"order": self.order, "amount": 1}


@pytest.fixture
def registered(shared: Lab) -> Callable[[], Registered]:
    def one() -> Registered:
        order, held = number(), shared.start()
        ask = request(shared.b.proof(held.run_id)["step"], order)
        shared.b.hosted(lambda sessions: TurnJournal(shared.b.execution(sessions, held)).turn(ask.step, AGENT, 0, json.dumps({"calls": [{"arguments": json.dumps(ask.arguments)}]}), (ask,)))
        return Registered(shared, order, held, shared.commands(held.run_id)[0].id)

    return one


@pytest.mark.parametrize("first", ["cancel", "permit"])
def test_a_cancellation_and_a_permit_see_each_other(shared: Lab, registered: Callable[[], Registered], monkeypatch: pytest.MonkeyPatch, first: str) -> None:
    runs = [registered() for _ in range(LAPS)]
    ledger_clock = sending.clock

    async def cancel(sessions: Sessions, one: Registered) -> str:
        async with sessions() as db, db.begin():
            return str((await shared.b.cancelling(db, one.held.run_id)).status)

    async def race(sessions: Sessions, one: Registered) -> str:
        if first == "cancel":
            async with sessions() as db, db.begin():
                status = (await shared.b.cancelling(db, one.held.run_id)).status
                late = asyncio.create_task(one.sending(sessions)._permit(one.arguments))
                assert await shared.b.blocked(late)
            with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
                await late
            return str(status)
        other: asyncio.Task[str] | None = None

        async def slow(db: AsyncSession) -> Any:
            """Called with every lock of the permit held."""
            nonlocal other
            if other is None:
                other = asyncio.create_task(cancel(sessions, one))
                assert await shared.b.blocked(other)
            return await ledger_clock(db)

        monkeypatch.setattr(sending, "clock", slow)
        assert await one.sending(sessions)._permit(one.arguments) == one.arguments
        assert other is not None
        return await other

    for one in runs:
        status = shared.b.hosted(lambda sessions, one=one: race(sessions, one))  # type: ignore[misc]
        permits, state = shared.counts(one.order)[0], shared.commands(one.held.run_id)[0].state
        assert (status, permits, state) == (("cancelled", 0, "withdrawn") if first == "cancel" else ("cancel_requested", 1, "open"))
        shared.b.proof(one.held.run_id)


@pytest.mark.parametrize("error", [None, "workflow_failed", "progress_unreadable"])
def test_no_end_hides_an_unknown_outcome(shared: Lab, registered: Callable[[], Registered], error: str | None) -> None:
    one = registered()
    shared.b.hosted(lambda sessions: one.sending(sessions)._permit(one.arguments))
    if error == "progress_unreadable":
        shared.b.host(lambda db: interrupt(db, shared.b.generation, one.held, error))
    else:
        shared.b.host(lambda db: finish(db, shared.b.access, shared.b.generation, one.held, error=error))
    assert shared.end(one.held.run_id) == ("interrupted", "outcome_unknown") and shared.commands(one.held.run_id)[0].state == "unknown"
    before = shared.b.rows(one.held.run_id)
    # The answer arrives after all. It is kept, and neither the Run nor the command changes.
    finding = Finding("applied", "response", "p", "P-1")
    with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
        shared.b.hosted(lambda sessions: one.sending(sessions)._conclude(finding, attempt=1))
    after = shared.b.rows(one.held.run_id)
    assert {name for name in after if after[name] != before[name]} == {"t_ai_run_receipts", "sends"} and shared.receipts(one.held.run_id) == [("response", "applied", "P-1")]


@pytest.mark.parametrize("late", [False, True])
def test_a_receiver_that_contradicts_itself_stops_the_run(shared: Lab, registered: Callable[[], Registered], late: bool) -> None:
    one = registered()
    shared.b.hosted(lambda sessions: one.sending(sessions)._permit(one.arguments))
    if late:
        old, one = one, Registered(shared, one.order, shared.heir(one.held.run_id), one.command)
        shared.b.hosted(lambda sessions: one.sending(sessions)._conclude(Finding("applied", "lookup", "a", "P-1")))
        with pytest.raises(Refused):
            shared.b.hosted(lambda sessions: old.sending(sessions)._conclude(Finding("not_applied", "response", "b"), attempt=1))
        assert shared.told(one.held.run_id)[0, 0].kind == "text"
    else:
        with shared.b.engine.begin() as db:
            db.execute(sa.insert(RunReceipt).values(command_id=one.command, source="response", proof_digest="b", verdict="not_applied", observed_at=sa.func.now()))
        with pytest.raises(OutcomeUnknown):
            shared.b.hosted(lambda sessions: one.sending(sessions)._conclude(Finding("applied", "lookup", "a", "P-1")))
        assert shared.told(one.held.run_id) == {}
    assert shared.commands(one.held.run_id)[0].state == "conflict"
    # Not even the graph may end as if nothing had happened.
    shared.b.host(lambda db: finish(db, shared.b.access, shared.b.generation, one.held, error=None))
    assert shared.end(one.held.run_id) == ("interrupted", "outcome_unknown") and shared.commands(one.held.run_id)[0].state == "conflict"
