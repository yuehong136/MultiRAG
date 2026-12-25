"""Who is responsible for an action outside, decided by PostgreSQL before anything is sent."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Iterator, Sequence
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agent.progress import CallResult, SavedTurn, ToolRequest, ToolTarget
from api.db.db_models import User
from api.db.run_models import RunCommand, RunPermit, RunReceipt, RunToolCall, RunTurn
from api.run_platform import turns
from api.run_platform.commands import Refused
from api.run_platform.endings import finish
from api.run_platform.execution import Sessions
from api.run_platform.lease import Held, interrupt
from api.run_platform.progress import PostgresJournal
from api.run_platform.tools import Action, ToolPolicy, Tools
from tests.support.run_bench import Bench, bench, small

pytestmark = pytest.mark.integration

LAPS = 20
NODE = "Agent:work"
Call = tuple[str, dict[str, Any]]
PAY = Action("bank-1", "pay", "status", "number", key=("order",))
TOOLS = Tools(
    [
        ToolPolicy("mcp-a", "pay", "side_effect", "single_use", PAY),
        # Another connection to the same account.
        ToolPolicy("mcp-b", "pay", "side_effect", "single_use", PAY),
        ToolPolicy("mcp-a", "note", "side_effect", "single_use", Action("bank-1", "note", "status", "number", key_argument="request")),
        ToolPolicy("mcp-a", "look", "read", "reusable"),
    ]
)


@pytest.fixture(scope="module")
def shared(tmp_path_factory: pytest.TempPathFactory, postgres_service: None) -> Iterator[Bench]:
    with bench(tmp_path_factory.mktemp("actions")) as value:
        yield value


@pytest.fixture(scope="module")
def target(shared: Bench) -> dict[str, Any]:
    return shared.canvas(small())


def working(b: Bench, target: dict[str, Any]) -> Held:
    """A Run that executes a step, whatever its nodes are."""
    return b.take(b.ready(target))


def journal(b: Bench, sessions: Sessions, held: Held) -> PostgresJournal:
    return PostgresJournal(b.execution(sessions, held, TOOLS), small())


def requests(step: int, calls: Sequence[Call], *, turn: int = 0, invalid: int | None = None) -> tuple[ToolRequest, ...]:
    def request(slot: int, tool: str, arguments: dict[str, Any]) -> ToolRequest:
        server, _, name = tool.partition("/")
        return ToolRequest(step, NODE, turn, slot, ToolTarget(server, name, None), arguments, "Broken arguments" if slot == invalid else None, lambda result: json.dumps(result.fields()))

    return tuple(request(slot, *call) for slot, call in enumerate(calls))


async def ask(b: Bench, sessions: Sessions, held: Held, step: int, *calls: Call, turn: int = 0, invalid: int | None = None) -> SavedTurn:
    return await journal(b, sessions, held).turn(step, NODE, turn, "{}", requests(step, calls, turn=turn, invalid=invalid))


def asked(b: Bench, held: Held, *calls: Call, turn: int = 0, invalid: int | None = None) -> SavedTurn:
    step = b.proof(held.run_id)["step"]
    return b.hosted(lambda sessions: ask(b, sessions, held, step, *calls, turn=turn, invalid=invalid))


def slots(b: Bench, run_id: str) -> dict[tuple[int, int], tuple[str | None, str | None]]:
    with b.engine.connect() as reader:
        return {(row.turn, row.slot): (row.command_id, row.role) for row in reader.execute(sa.select(RunToolCall.__table__).where(RunToolCall.run_id == run_id))}


def commands(b: Bench, *run_ids: str) -> list[Any]:
    with b.engine.connect() as reader:
        return list(reader.execute(sa.select(RunCommand.__table__).where(RunCommand.run_id.in_(run_ids)).order_by(RunCommand.created_at)))


def pay(order: Any, amount: int = 100, server: str = "mcp-a") -> Call:
    return f"{server}/pay", {"order": order, "amount": amount}


def number() -> str:
    return "A-" + uuid4().hex[:12]


@pytest.mark.parametrize("wrong", ["undeclared", "missing", "ambiguous", "invalid", "contradiction", "elsewhere"])
def test_one_wrong_call_registers_nothing(shared: Bench, target: dict[str, Any], wrong: str) -> None:
    held, good = working(shared, target), number()
    last: Call = {
        "undeclared": ("mcp-a/other", {"order": number()}),
        "missing": ("mcp-a/pay", {"amount": 1}),
        "ambiguous": pay(" A-1"),
        "invalid": pay(number()),
        "contradiction": pay(good, 120),
        "elsewhere": pay(number()),
    }[wrong]
    if wrong == "elsewhere":
        asked(shared, working(shared, target), (last[0], last[1] | {"amount": 7}))
    saved = asked(shared, held, pay(good), ("mcp-a/look", {}), last, invalid=2 if wrong == "invalid" else None)
    assert commands(shared, held.run_id) == [] and set(slots(shared, held.run_id).values()) == {(None, None)}
    results = [CallResult.of(json.loads(saved.results[slot])) for slot in range(3)]
    assert {result.kind for result in results} == {"refused"}
    # Only the wrong call is told what is wrong with it.
    assert results[0].text == results[1].text != results[2].text and good not in str(results)
    # The model corrects the batch, and the first number is still free.
    asked(shared, held, pay(good), turn=1)
    assert [row.state for row in commands(shared, held.run_id)] == ["open"]


def test_the_same_document_is_one_action_whoever_connects(shared: Bench, target: dict[str, Any]) -> None:
    held, order = working(shared, target), number()
    asked(shared, held, pay(order), pay(order, server="mcp-b"), pay(number()), ("mcp-a/note", {"text": "x"}), ("mcp-a/note", {"text": "x"}))
    rows, found = commands(shared, held.run_id), slots(shared, held.run_id)
    assert len(rows) == 4 and len({row.business_key for row in rows}) == 4
    assert found[0, 0][0] == found[0, 1][0] and [found[0, slot][1] for slot in range(5)] == ["issuer", "observer", "issuer", "issuer", "issuer"]
    # Digests only. Neither the number nor the amount is kept here.
    assert order not in str(rows)


def test_only_one_of_two_runs_becomes_responsible(shared: Bench, target: dict[str, Any]) -> None:
    pairs = [(working(shared, target), working(shared, target)) for _ in range(2)]
    step = shared.proof(pairs[0][0].run_id)["step"]

    async def compete(sessions: Sessions) -> Counter[tuple[int, bool]]:
        won = Counter[tuple[int, bool]]()
        for turn in range(LAPS):
            for number_of_pair, (one, two) in enumerate(pairs):
                order = pay(number())
                holders = (one, two) if turn % 2 else (two, one)
                await asyncio.gather(*(ask(shared, sessions, held, step, order, turn=turn) for held in holders))
                async with sessions() as db:
                    rows = (
                        await db.execute(sa.select(RunToolCall.run_id, RunToolCall.command_id, RunToolCall.role).where(RunToolCall.turn == turn, RunToolCall.run_id.in_([one.run_id, two.run_id])))
                    ).all()
                    assert len({row.command_id for row in rows}) == 1 and sorted(row.role for row in rows) == ["issuer", "observer"]
                    issuer = next(row.run_id for row in rows if row.role == "issuer")
                    assert await db.scalar(sa.select(RunCommand.run_id).where(RunCommand.id == rows[0].command_id)) == issuer
                    won[number_of_pair, issuer == one.run_id] += 1
        return won

    winners = shared.hosted(compete)
    # Whoever starts first changes every lap, so no Run may win them all.
    assert sum(winners.values()) == 2 * LAPS and len(winners) == 4, winners


def test_actions_in_opposite_order_do_not_deadlock(shared: Bench, target: dict[str, Any]) -> None:
    holders = [working(shared, target) for _ in range(3)]
    step = shared.proof(holders[0].run_id)["step"]

    async def cross(sessions: Sessions) -> None:
        for turn in range(LAPS):
            calls = [pay(number()) for _ in range(4)]
            orders = [calls, calls[::-1], [calls[2], calls[0], calls[3], calls[1]]]
            await asyncio.gather(*(ask(shared, sessions, held, step, *order, turn=turn) for held, order in zip(holders, orders, strict=True)))

    shared.hosted(cross)
    rows = commands(shared, *(held.run_id for held in holders))
    assert len(rows) == 4 * LAPS
    for held in holders:
        assert Counter(role for _, role in slots(shared, held.run_id).values())["issuer"] == sum(row.run_id == held.run_id for row in rows)


@pytest.mark.parametrize("end", ["cancel", "fail", "interrupt"])
def test_an_issuer_that_ends_lets_go_and_its_observer_gets_nothing(shared: Bench, target: dict[str, Any], end: str) -> None:
    issuer, observer, later = (working(shared, target) for _ in range(3))
    step = shared.proof(observer.run_id)["step"]
    orders = [pay(number()) for _ in range(3)]
    asked(shared, issuer, *orders)
    asked(shared, observer, *orders)

    async def leave(db: AsyncSession) -> None:
        if end == "cancel":
            await shared.cancelling(db, issuer.run_id)
        elif end == "fail":
            await finish(db, shared.access, shared.generation, issuer, error="workflow_failed")
        else:
            await interrupt(db, shared.generation, issuer, "progress_unreadable")

    async def meanwhile(sessions: Sessions) -> SavedTurn:
        """The observer asks again while the issuer is ending. It has to wait for the outcome."""
        async with sessions() as db, db.begin():
            await leave(db)
            late = asyncio.create_task(ask(shared, sessions, observer, step, *reversed(orders), turn=1))
            assert await shared.blocked(late)
        return await late

    refused = shared.hosted(meanwhile)
    assert [row.state for row in commands(shared, issuer.run_id)] == ["withdrawn"] * 3
    assert all("Only a new run" in text for text in refused.results.values()) and len(refused.results) == 3
    assert commands(shared, observer.run_id) == []
    asked(shared, later, *orders)
    assert {role for _, role in slots(shared, later.run_id).values()} == {"issuer"}


def test_another_tenant_learns_only_that_the_number_is_taken(shared: Bench, target: dict[str, Any]) -> None:
    held, order = working(shared, target), number()
    asked(shared, held, pay(order))
    with shared.neighbour() as other:
        stranger = working(other, other.canvas(small()))
        for turn, call in enumerate([pay(order), pay(order, 120)]):
            saved = asked(other, stranger, call, turn=turn)
            assert json.loads(saved.results[0])["text"] == "This business key is already in use."
        assert commands(other, stranger.run_id) == []


OUTCOMES: dict[str, tuple[str, str, bool]] = {
    "applied": ("text", "already carried out", True),
    "not_applied": ("error", "ended without carrying it out", False),
    "withdrawn": ("error", "ended without carrying it out", False),
    "unknown": ("error", "not known whether", False),
    "conflict": ("error", "not known whether", False),
    "open": ("error", "Another run is carrying out", False),
}


@pytest.mark.parametrize("state", OUTCOMES)
def test_an_observer_waits_and_hears_only_the_outcome(shared: Bench, target: dict[str, Any], monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    issuer, observer = working(shared, target), working(shared, target)
    order = pay(number())
    asked(shared, issuer, order)
    asked(shared, observer, order)
    step, command = shared.proof(observer.run_id)["step"], commands(shared, issuer.run_id)[0]
    monkeypatch.setattr(turns, "OBSERVE", 1.0 if state == "open" else 30.0)

    async def never() -> CallResult:
        raise AssertionError("An observer must not send")

    async def watch(sessions: Sessions) -> str:
        waiting = asyncio.create_task(journal(shared, sessions, observer).perform(requests(step, [order])[0], never))
        await asyncio.sleep(0.3)
        assert not waiting.done()
        if state != "open":
            async with sessions() as db, db.begin():
                if state == "applied":
                    db.add(RunReceipt(command_id=command.id, source="response", proof_digest="p", verdict="applied", reference="R-7", observed_at=command.created_at))
                await db.execute(sa.update(RunCommand).where(RunCommand.id == command.id).values(state=state, settled_at=command.created_at))
        return await waiting

    kind, text, numbered = OUTCOMES[state]
    result = CallResult.of(json.loads(shared.hosted(watch)))
    assert result.kind == kind and text in result.text and ("R-7" in result.text) == numbered and "Nothing was sent by this call" in result.text
    assert issuer.run_id not in result.text and command.id not in result.text
    with shared.engine.connect() as reader:
        assert reader.scalar(sa.select(sa.func.count()).select_from(RunPermit)) == 0
        assert reader.scalar(sa.select(RunToolCall.document).where(RunToolCall.run_id == observer.run_id)) == json.dumps(result.fields())


def test_who_lost_access_does_not_hear_the_outcome(shared: Bench, target: dict[str, Any]) -> None:
    issuer, observer = working(shared, target), working(shared, target)
    order = pay(number())
    asked(shared, issuer, order)
    asked(shared, observer, order)
    step = shared.proof(observer.run_id)["step"]
    shared.update(RunCommand, RunCommand.run_id == issuer.run_id, state="applied", settled_at=sa.func.now())
    shared.update(User, User.id == shared.owner, is_active=False)
    try:

        async def never() -> CallResult:
            raise AssertionError("An observer must not send")

        with pytest.raises(Refused, match="RUN_NOT_FOUND"):
            shared.hosted(lambda sessions: journal(shared, sessions, observer).perform(requests(step, [order])[0], never))
    finally:
        shared.update(User, User.id == shared.owner, is_active=True)
    with shared.engine.connect() as reader:
        assert reader.scalar(sa.select(RunToolCall.document).where(RunToolCall.run_id == observer.run_id)) is None


@pytest.mark.parametrize("table", [RunTurn, RunCommand, RunToolCall])
def test_a_refused_write_leaves_no_part_of_a_batch(shared: Bench, target: dict[str, Any], table: Any) -> None:
    held = working(shared, target)
    before, name = shared.rows(held.run_id), table.__tablename__
    with shared.engine.begin() as db:
        db.exec_driver_sql("CREATE OR REPLACE FUNCTION usr_ai.refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'refused'; END $$")
        db.exec_driver_sql(f"CREATE TRIGGER refuse BEFORE INSERT ON usr_ai.{name} FOR EACH ROW EXECUTE FUNCTION usr_ai.refuse()")
    try:
        with pytest.raises(sa.exc.DBAPIError):
            asked(shared, held, pay(number()), ("mcp-a/look", {}))
    finally:
        with shared.engine.begin() as db:
            db.exec_driver_sql(f"DROP TRIGGER refuse ON usr_ai.{name}")
    assert shared.rows(held.run_id) == before


def test_an_expired_lease_registers_nothing(shared: Bench, target: dict[str, Any]) -> None:
    held = working(shared, target)
    shared.expire(held.run_id)
    with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
        asked(shared, held, pay(number()))
    heir = shared.take(held.run_id, owner="next", lease=timedelta(minutes=5))
    with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
        asked(shared, held, pay(number()))
    assert commands(shared, held.run_id) == []
    asked(shared, heir, pay(number()))
    assert len(commands(shared, held.run_id)) == 1
