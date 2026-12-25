"""An action that a person has to confirm. Nothing may leave before that, and nothing because of it alone."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from datetime import timedelta
from functools import partial
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import User, UserCanvasVersion
from api.db.run_models import Run, RunInteraction, RunPermit
from api.db.services.canvas_run_access import background_access
from api.run_platform import approvals, ledger, turns
from api.run_platform.commands import Refused, RunSnapshot
from api.run_platform.endings import finish
from api.run_platform.execution import Sessions
from api.run_platform.lease import Held
from api.run_platform.maintenance import settle_ownerless
from api.run_platform.progress import PostgresJournal, advance
from api.run_platform.sending import Sending
from api.run_platform.settler import Clerk, Pace, Settler
from api.run_platform.tools import Tools
from api.run_platform.turns import TurnJournal
from tests.support.agent_turns import AGENT, agent_params
from tests.support.canvas_path_reset import dag_dsl
from tests.support.run_approvals import RECORDS, Desk
from tests.support.run_bench import BANK, COUNT, END, FORM, banking, small
from tests.support.run_lab import Call, Lab, lab, losing, number, pay, register
from tests.support.run_outside import question

pytestmark = pytest.mark.integration

LAPS = 20
NOTHING, ONCE = (0, 0, 0, 0), (1, 1, 1, 1)
OTHER, SECOND = "Agent:other", "UserFillUp:second"


def asking(**changes: Any) -> Tools:
    """``pay`` needs an approval. ``settle`` and ``note`` do not."""
    return banking(approvals=Desk(), approval=True, **changes)


@pytest.fixture(scope="module")
def shared(tmp_path_factory: pytest.TempPathFactory, postgres_service: None) -> Iterator[Lab]:
    with lab(tmp_path_factory.mktemp("approvals"), asking()) as value:
        RECORDS.create(value.b.engine)
        yield value


@pytest.fixture(autouse=True)
def connected(shared: Lab, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with shared.connected(monkeypatch):
        yield
    shared.b.update(User, User.id == shared.b.owner, is_active=True)
    shared.b.update(UserCanvasVersion, UserCanvasVersion.id == shared.target["revision"], release=True)


def record(shared: Lab, order: str) -> Any:
    """The latest confirmation for one document."""
    with shared.b.engine.connect() as reader:
        rows = reader.execute(sa.select(RECORDS).where(RECORDS.c.summary.contains(order)).order_by(RECORDS.c.expires_at.desc())).all()
    return rows[0] if rows else None


def records(shared: Lab) -> int:
    with shared.b.engine.connect() as reader:
        return reader.scalar(sa.select(sa.func.count()).select_from(RECORDS)) or 0


async def deciding(shared: Lab, db: AsyncSession, order: str, state: Any = "confirmed", person: str = "") -> bool:
    return await Desk().decide(db, shared.b.generation, record(shared, order).confirmation_id, person or shared.b.owner, state)


def decide(shared: Lab, order: str, state: Any = "confirmed", person: str = "") -> bool:
    return shared.b.host(lambda db: deciding(shared, db, order, state, person))


def snapshot(shared: Lab, run_id: str) -> RunSnapshot:
    async def read(db: AsyncSession) -> RunSnapshot:
        return await ledger.snapshot(db, await db.get_one(Run, run_id))

    return shared.b.host(read)


def waiting(shared: Lab, *orders: str) -> str:
    """A Run whose first batch pays all of these, and waits for a person."""
    held = shared.start([pay(order) for order in orders])
    assert shared.execute(held) == "waiting_input"
    return held.run_id


def states(shared: Lab, run_id: str) -> list[str]:
    return [row.state for row in shared.commands(run_id)]


def asked(shared: Lab) -> int:
    return len(shared.world.records("asked"))


def test_nothing_of_a_batch_starts_before_all_of_it_is_approved(shared: Lab) -> None:
    one, two, free = number(), number(), number()
    before, looks = asked(shared), len(shared.world.records("received"))
    held = shared.start([pay(one), ("look", {"n": 1}), pay(two), pay(free, tool="settle")], [("look", {"n": 2})])
    assert shared.execute(held) == "waiting_input"
    wait = snapshot(shared, held.run_id).interaction
    assert wait is not None and wait.forms == {} and wait.approvals == sorted(record(shared, order).confirmation_id for order in (one, two))
    assert wait.expires_at <= record(shared, one).expires_at and shared.told(held.run_id) == {}
    assert json.loads(record(shared, one).summary) == {"order": one, "amount": 100} and record(shared, one).tool_name == "bank/pay"
    assert decide(shared, one) and shared.b.proof(held.run_id)["status"] == "waiting_input"
    assert [shared.counts(order) for order in (one, two, free)] == [NOTHING] * 3 and len(shared.world.records("received")) == looks
    assert decide(shared, two) and shared.b.proof(held.run_id)["status"] == "queued"
    assert shared.execute(shared.take(held.run_id)) == "finished"
    assert [shared.counts(order) for order in (one, two, free)] == [ONCE] * 3
    assert [record(shared, order).state for order in (one, two)] == ["consumed"] * 2
    with shared.b.engine.connect() as reader:
        permits = reader.execute(sa.select(RunPermit.approval_ref).where(RunPermit.command_id.in_(shared.keys(one) | shared.keys(two) | shared.keys(free)))).scalars()
        assert set(permits) == {record(shared, one).confirmation_id, record(shared, two).confirmation_id, None}
    # The model was asked once for each turn, although two processes have carried the Run.
    assert asked(shared) - before == 3 and shared.b.proof(held.run_id)["events"].count("interaction.required") == 2


# What the model sends beside two good calls, and whether it hears of it. Text that is no JSON object of its own ends the turn.
BROKEN: dict[str, tuple[Call, bool]] = {
    "other order": (("pay", '{"order":"X-1","order":"X-2"}'), False),
    "other amount": (("pay", '{"order":"X-1","amount":1,"amount":2}'), False),
    "cut": (("pay", '{"order":'), False),
    "no number": (("pay", '{"order":"X-1","amount":NaN}'), False),
    "list": (("pay", "[]"), True),
    "null": (("pay", "null"), True),
    "no order": (("pay", '{"amount":1}'), True),
    "unknown": (("steal", '{"order":"X-1"}'), True),
}


@pytest.mark.parametrize("position", [0, 1])
@pytest.mark.parametrize("case", BROKEN)
def test_a_broken_batch_asks_nobody_and_registers_nothing(shared: Lab, case: str, position: int) -> None:
    order, (broken, told) = number(), BROKEN[case]
    batch: list[Call] = [pay(order), pay(number(), tool="settle")]
    batch.insert(position, broken)
    held, before = shared.start(batch), records(shared)
    if told:
        assert shared.execute(held) == "finished" and [result.kind for result in shared.told(held.run_id).values()] == ["refused"] * 3
    else:
        with pytest.raises(RuntimeError, match="Model execution failed"):
            shared.execute(held)
        assert shared.told(held.run_id) == {}
    assert records(shared) == before and shared.commands(held.run_id) == []
    assert shared.counts(order) == shared.counts("X-1") == shared.counts("X-2") == NOTHING
    # The document is still free.
    assert waiting(shared, order) and record(shared, order).state == "pending"


def test_a_declined_action_takes_its_batch_with_it(shared: Lab) -> None:
    one, two, free = number(), number(), number()
    held = shared.start([pay(one), pay(two), pay(free, tool="settle")])
    assert shared.execute(held) == "waiting_input"
    # Nobody has to answer the other question first, and nobody can afterwards.
    assert decide(shared, one, "cancelled") and shared.b.proof(held.run_id)["status"] == "queued"
    assert shared.execute(shared.take(held.run_id)) == "finished"
    told = shared.told(held.run_id)
    assert "was not approved. Nothing was sent" in told[0, 0].text and all("another action of this batch was not approved" in told[0, slot].text for slot in (1, 2))
    assert [shared.counts(order) for order in (one, two, free)] == [NOTHING] * 3 and states(shared, held.run_id) == ["withdrawn"] * 3
    assert not decide(shared, two) and record(shared, two).state == "pending"
    # The number is free, and a new command needs an approval of its own.
    again = waiting(shared, one)
    assert record(shared, one).state == "pending" and decide(shared, one)
    assert shared.execute(shared.take(again)) == "finished" and shared.counts(one) == ONCE


def test_only_the_person_of_the_run_decides_and_only_once(shared: Lab) -> None:
    order = number()
    run_id = waiting(shared, order)
    before = shared.b.rows(run_id)
    assert not decide(shared, order, person="somebody-else") and shared.b.rows(run_id) == before
    assert decide(shared, order) and shared.b.proof(run_id)["events"].count("interaction.submitted") == 2
    after = shared.b.rows(run_id)
    assert not decide(shared, order) and not decide(shared, order, "cancelled") and shared.b.rows(run_id) == after
    assert shared.execute(shared.take(run_id)) == "finished" and shared.counts(order) == ONCE
    assert not decide(shared, order) and record(shared, order).state == "consumed"


def test_the_interaction_command_cannot_approve(shared: Lab) -> None:
    order = number()
    run_id = waiting(shared, order)
    before = shared.b.rows(run_id)
    for response in ({}, {FORM: {"name": "yes"}}):
        with pytest.raises(Refused, match="INTERACTION_STATE_CONFLICT"):
            shared.b.answer(run_id, response)
    assert shared.b.rows(run_id) == before and record(shared, order).state == "pending"


def cancel(shared: Lab, run_id: str) -> None:
    assert shared.b.cancel(run_id) == "cancelled"


def expire(shared: Lab, run_id: str) -> None:
    """Only the stored times move, never a clock."""
    past = sa.func.clock_timestamp()
    shared.b.update(RunInteraction, RunInteraction.run_id == run_id, RunInteraction.state == "open", expires_at=past)
    with shared.b.engine.begin() as db:
        db.execute(sa.update(RECORDS).where(RECORDS.c.run_id == run_id).values(expires_at=past))
    run, wait = shared.b.run(run_id), snapshot(shared, run_id).interaction
    assert wait is not None
    assert shared.b.host(lambda db: settle_ownerless(db, shared.b.generation, run_id, expected_version=run.version, waiting=(wait.interaction_id, wait.revision)))


@pytest.mark.parametrize("end", [cancel, expire])
def test_an_approval_that_comes_after_the_end_changes_nothing(shared: Lab, end: Callable[[Lab, str], None]) -> None:
    order = number()
    run_id = waiting(shared, order)
    end(shared, run_id)
    before = shared.b.rows(run_id)
    assert (shared.b.proof(run_id)["status"], states(shared, run_id)) == ("cancelled", ["withdrawn"])
    assert not decide(shared, order) and shared.b.rows(run_id) == before and shared.counts(order) == NOTHING


def test_an_approval_that_nobody_gives_ends_the_run_without_an_operator(shared: Lab) -> None:
    late, patient = number(), number()
    run_id, other = waiting(shared, late), waiting(shared, patient)
    shared.b.update(RunInteraction, RunInteraction.run_id == run_id, RunInteraction.state == "open", expires_at=sa.func.clock_timestamp())

    async def upkeep(sessions: Sessions) -> None:
        leaving = asyncio.Event()
        task = asyncio.create_task(Settler(Clerk(sessions, shared.b.generation, background_access), Pace(busy=0.1, idle=0.1)).run(leaving))
        for _ in range(100):
            if shared.b.run(run_id).terminal_at:
                break
            await asyncio.sleep(0.05)
        leaving.set()
        await asyncio.wait_for(task, 10)

    shared.b.hosted(upkeep)
    proof = shared.b.proof(run_id)
    assert (proof["status"], proof["reason"], states(shared, run_id)) == ("cancelled", "expired", ["withdrawn"]) and shared.b.run(other).status == "waiting_input"
    # The number is free, and the late click finds nothing to approve.
    assert not decide(shared, late) and shared.counts(late) == NOTHING and waiting(shared, late)


@pytest.mark.parametrize("first", ["approval", "expiry"])
def test_an_approval_and_the_end_of_its_wait_exclude_each_other(shared: Lab, first: str) -> None:
    for _ in range(LAPS):
        order = number()
        run_id = waiting(shared, order)
        # The wait is over, and the record itself is not.
        shared.b.update(RunInteraction, RunInteraction.run_id == run_id, RunInteraction.state == "open", expires_at=sa.func.clock_timestamp())
        run, wait = shared.b.run(run_id), snapshot(shared, run_id).interaction
        assert wait is not None

        async def approve(db: AsyncSession, order: str = order) -> bool:
            return await deciding(shared, db, order)

        async def close(db: AsyncSession, run: Run = run, wait: Any = wait) -> bool:
            return await settle_ownerless(db, shared.b.generation, run.id, expected_version=run.version, waiting=(wait.interaction_id, wait.revision))

        steps = (approve, close) if first == "approval" else (close, approve)
        won, lost = shared.b.hosted(lambda sessions, steps=steps: shared.b.overlap(sessions, *steps))
        proof = shared.b.proof(run_id)
        # Whoever is late cannot approve, even if nobody has closed the wait yet.
        assert (won, lost) == ((False, True) if first == "approval" else (True, False)) and (proof["status"], proof["reason"]) == ("cancelled", "expired")
        assert states(shared, run_id) == ["withdrawn"] and shared.counts(order) == NOTHING


def forget(shared: Lab, order: str) -> None:
    with shared.b.engine.begin() as db:
        db.execute(sa.delete(RECORDS).where(RECORDS.c.confirmation_id == record(shared, order).confirmation_id))


def outdate(shared: Lab, order: str) -> None:
    with shared.b.engine.begin() as db:
        db.execute(sa.update(RECORDS).where(RECORDS.c.confirmation_id == record(shared, order).confirmation_id).values(expires_at=sa.func.clock_timestamp()))


def replace(shared: Lab, order: str) -> None:
    """The record was made for other arguments."""
    with shared.b.engine.begin() as db:
        db.execute(sa.update(RECORDS).where(RECORDS.c.confirmation_id == record(shared, order).confirmation_id).values(action_digest="0" * 64))


def redeclare(shared: Lab, order: str) -> None:
    shared.b.tools = asking(account="bank-2")


@pytest.mark.parametrize("change", [forget, outdate, replace, redeclare])
def test_an_approval_that_does_not_fit_any_more_permits_nothing(shared: Lab, change: Callable[[Lab, str], None]) -> None:
    order = number()
    run_id = waiting(shared, order)
    assert decide(shared, order)
    change(shared, order)
    assert shared.execute(shared.take(run_id)) == "finished"
    assert shared.counts(order) == NOTHING and states(shared, run_id) == ["withdrawn"] and "Nothing was sent" in shared.told(run_id)[0, 0].text
    assert change is forget or record(shared, order).state == "confirmed"


@pytest.mark.parametrize("change", ["disabled", "withdrawn", "other arguments"])
def test_an_approval_does_not_replace_the_right_to_act(shared: Lab, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    order, permit = number(), Sending._permit
    run_id = waiting(shared, order)
    assert decide(shared, order)
    held = shared.take(run_id)

    async def later(self: Sending, arguments: dict[str, Any]) -> dict[str, Any]:
        if change == "disabled":
            shared.b.update(User, User.id == shared.b.owner, is_active=False)
        elif change == "withdrawn":
            shared.b.update(UserCanvasVersion, UserCanvasVersion.id == shared.target["revision"], release=False)
        else:
            arguments = arguments | {"amount": 120}
        return await permit(self, arguments)

    monkeypatch.setattr(Sending, "_permit", later)
    assert shared.execute(held) in ("ProgressError", "ProgressUnreadable")
    assert shared.counts(order) == NOTHING and record(shared, order).state == "confirmed" and shared.told(run_id) == {}


# Where the process ends, and whether the approval was used up by then.
CRASHES: dict[str, tuple[type, str, bool, tuple[int, int, int, int], str]] = {
    "before the permit": (Sending, "_permit", False, ONCE, "finished"),
    "with a permit": (Sending, "_permit", True, (1, 0, 0, 0), "OutcomeUnknown"),
    "with the answer": (Sending, "_conclude", False, ONCE, "finished"),
}


@pytest.mark.parametrize("point", CRASHES)
def test_one_approval_is_worth_one_permit_whoever_uses_it(shared: Lab, monkeypatch: pytest.MonkeyPatch, point: str) -> None:
    owner, method, done, counts, result = CRASHES[point]
    order = number()
    run_id = waiting(shared, order)
    assert decide(shared, order)
    with monkeypatch.context() as patch:
        losing(patch, owner, method, done=done)
        assert shared.execute(shared.take(run_id)) == "ProgressError"
    assert record(shared, order).state == ("confirmed" if point == "before the permit" else "consumed")
    assert shared.execute(shared.heir(run_id)) == result and shared.counts(order) == counts and record(shared, order).state == "consumed"


def test_looking_for_an_approval_is_no_progress(shared: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    """A host that always dies on its way to the permit must not be replaced for ever."""
    order = number()
    run_id = waiting(shared, order)
    assert decide(shared, order)
    held = shared.take(run_id)
    losing(monkeypatch, Sending, "_permit", done=False)
    for takeovers in (0, 1, 2, 3):
        assert shared.b.proof(run_id)["takeovers"] == takeovers and shared.execute(held) == "ProgressError"
        if takeovers < 3:
            held = shared.heir(run_id)
    shared.b.expire(run_id)
    with pytest.raises(AssertionError):
        shared.take(run_id)
    assert shared.end(run_id) == ("interrupted", "no_progress") and states(shared, run_id) == ["withdrawn"] and shared.counts(order) == NOTHING


@pytest.mark.parametrize("ended", ["registered", "waiting"])
def test_an_approval_can_be_given_while_nobody_works(shared: Lab, monkeypatch: pytest.MonkeyPatch, ended: str) -> None:
    order, before = number(), asked(shared)
    held = shared.start([pay(order)])
    with monkeypatch.context() as patch:
        # The process ends before it could say that it waits.
        losing(patch, *((TurnJournal, "turn") if ended == "registered" else (PostgresJournal, "approved")), done=ended == "registered")
        assert shared.execute(held) == "ProgressError"
    assert shared.b.proof(held.run_id)["status"] == "running" and decide(shared, order)
    assert shared.execute(shared.heir(held.run_id)) == "finished" and shared.counts(order) == ONCE and asked(shared) - before == 2


def test_an_approval_that_overtakes_the_wait_is_not_lost(shared: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    """The person answers after the executor has looked and before it has said that it waits."""
    order, ask = number(), approvals.ask
    held = shared.start([pay(order)])

    async def slow(*args: Any) -> bool:
        assert await asyncio.to_thread(decide_elsewhere)
        return await ask(*args)

    def decide_elsewhere() -> bool:
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:

            async def invoke() -> bool:
                engine = shared.b.place.engine()
                async with AsyncSession(engine) as db, db.begin():
                    result = await deciding(shared, db, order)
                await engine.dispose()
                return result

            return runner.run(invoke())

    monkeypatch.setattr("api.run_platform.progress.ask", slow)
    assert shared.execute(held) == "stopped" and shared.b.proof(held.run_id)["status"] == "running"
    monkeypatch.undo()
    with shared.connected(monkeypatch):
        assert shared.execute(shared.heir(held.run_id)) == "finished" and shared.counts(order) == ONCE


def pair() -> dict[str, Any]:
    """Two Agents and another node at the same time. The second Agent reads its question from the form."""
    dsl = dag_dsl({"begin": [FORM], FORM: [AGENT, OTHER, COUNT], AGENT: [END], OTHER: [END], COUNT: [END], END: []})
    nodes, simple = dsl["components"], small()["components"]
    nodes[FORM]["obj"]["params"]["inputs"] = {"name": {"type": "line", "name": "Private field"}}
    nodes[AGENT]["obj"]["params"] = agent_params(BANK)
    nodes[OTHER]["obj"]["params"] = agent_params(BANK, prompts=[{"role": "user", "content": f"{{{FORM}@name}}"}])
    nodes[COUNT]["obj"]["params"] = simple[COUNT]["obj"]["params"]
    nodes[END]["obj"]["params"]["content"] = [f"{{{AGENT}@content}} {{{OTHER}@content}} {{env.count}}"]
    return dsl


def test_two_agents_ask_at_once_and_go_on_one_by_one(shared: Lab) -> None:
    one, two, looks = number(), number(), len(shared.world.records("received"))
    held = shared.take(shared.b.start(shared.b.canvas(pair()), question([pay(one)], say="first")))
    assert shared.execute(held) == "waiting_input"
    shared.b.answer(held.run_id, {FORM: {"name": question([("look", {"n": 7})], [pay(two)], say="second")}})
    assert shared.execute(shared.take(held.run_id)) == "waiting_input"
    wait = snapshot(shared, held.run_id).interaction
    assert wait is not None and wait.approvals == sorted(record(shared, order).confirmation_id for order in (one, two))
    # A declined action of one Agent does not wait for the answer to the other one.
    assert decide(shared, one, "cancelled") and shared.execute(shared.take(held.run_id)) == "waiting_input"
    wait = snapshot(shared, held.run_id).interaction
    assert wait is not None and wait.approvals == [record(shared, two).confirmation_id] and shared.counts(two) == NOTHING
    assert decide(shared, two) and shared.execute(shared.take(held.run_id)) == "finished"
    assert shared.counts(one) == NOTHING and shared.counts(two) == ONCE and len(shared.world.records("received")) == looks + 2
    with shared.b.engine.connect() as reader:
        assert set(reader.scalars(sa.select(RunInteraction.applied_at.is_not(None)).where(RunInteraction.run_id == held.run_id))) == {True}


def test_an_answer_and_an_approval_can_belong_to_one_step(shared: Lab) -> None:
    dsl = dag_dsl({"begin": [FORM], FORM: [SECOND, AGENT], SECOND: [END], AGENT: [END], END: []})
    nodes = dsl["components"]
    for form in (FORM, SECOND):
        nodes[form]["obj"]["params"]["inputs"] = {"name": {"type": "line", "name": "Private field"}}
    nodes[AGENT]["obj"]["params"] = agent_params(BANK)
    nodes[END]["obj"]["params"]["content"] = [f"{{{SECOND}@name}} {{{AGENT}@content}}"]
    order = number()
    held = shared.take(shared.b.start(shared.b.canvas(dsl), question([pay(order)])))
    assert shared.execute(held) == "waiting_input"
    shared.b.answer(held.run_id, {FORM: {"name": "one"}})
    assert shared.execute(shared.take(held.run_id)) == "waiting_input"
    shared.b.answer(held.run_id, {SECOND: {"name": "two"}})
    assert shared.execute(shared.take(held.run_id)) == "waiting_input" and shared.counts(order) == NOTHING
    assert decide(shared, order)
    heir = shared.take(held.run_id)
    assert shared.execute(heir) == "finished" and shared.counts(order) == ONCE
    shared.b.host(lambda db: finish(db, shared.b.access, shared.b.generation, heir))
    assert shared.b.proof(held.run_id)["answer"] == "two done"


@pytest.mark.parametrize("swapped", [False, True])
@pytest.mark.parametrize("end", ["declined", "cancelled", "crashed"])
def test_an_observer_never_inherits_an_action_that_waits(shared: Lab, monkeypatch: pytest.MonkeyPatch, end: str, swapped: bool) -> None:
    """Two Runs want the same document. Whichever came first answers for it alone."""
    order = number()
    runs = [shared.start([pay(order)], [pay(order)]) for _ in range(2)]
    issuer, observer = reversed(runs) if swapped else runs
    monkeypatch.setattr(turns, "OBSERVE", 1.0)
    if end == "crashed":
        with monkeypatch.context() as patch:
            losing(patch, TurnJournal, "turn", done=True)
            assert shared.execute(issuer) == "ProgressError"
    else:
        assert shared.execute(issuer) == "waiting_input"
    if end == "cancelled":
        cancel(shared, issuer.run_id)
    elif end == "declined":
        assert decide(shared, order, "cancelled")
    # It has not registered yet, so a cancelled action is free for a command of its own.
    result = shared.execute(observer)
    assert shared.counts(order) == NOTHING
    if end == "cancelled":
        assert result == "waiting_input" and decide(shared, order) and shared.execute(shared.take(observer.run_id)) == "finished"
        assert shared.counts(order) == ONCE and states(shared, issuer.run_id) == ["withdrawn"]
        return
    assert result == "finished" and states(shared, observer.run_id) == [] and "Another run is carrying out" in shared.told(observer.run_id)[0, 0].text
    if end == "crashed":
        heir = shared.heir(issuer.run_id)
        assert shared.execute(heir) == "waiting_input" and decide(shared, order)
    result = shared.execute(shared.take(issuer.run_id))
    assert shared.counts(order) == (ONCE if end == "crashed" else NOTHING) and states(shared, observer.run_id) == []
    assert result == ("finished" if end == "crashed" else "waiting_input")


def test_whoever_watched_a_withdrawn_action_has_to_begin_again(shared: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    order = number()
    issuer = waiting(shared, order)
    observer = shared.start([pay(order)], [pay(order)])
    monkeypatch.setattr(turns, "OBSERVE", 30.0)

    async def both(sessions: Sessions) -> str:
        watching = asyncio.create_task(advance(sessions, shared.b.access, shared.b.generation, observer, tools=shared.b.tools))
        for _ in range(200):
            await asyncio.sleep(0.05)
            if shared.b.rows(observer.run_id)["t_ai_run_tool_calls"]:
                break
        async with sessions() as db, db.begin():
            assert (await shared.b.cancelling(db, issuer)).status == "cancelled"
        return await watching

    assert shared.b.hosted(both) == "finished"
    told = shared.told(observer.run_id)
    assert "ended without carrying it out" in told[0, 0].text and "Only a new run can take it over" in told[1, 0].text
    assert shared.counts(order) == NOTHING and not decide(shared, order) and states(shared, observer.run_id) == []


@pytest.mark.parametrize("first", ["decide", "cancel"])
def test_a_decision_and_a_cancellation_see_each_other(shared: Lab, first: str) -> None:
    for _ in range(LAPS):
        order = number()
        run_id = registered(shared, order)
        decision, cancellation = partial(deciding, shared, order=order), partial(shared.b.cancelling, run_id=run_id)
        steps = (decision, cancellation) if first == "decide" else (cancellation, decision)
        results = shared.b.hosted(lambda sessions, steps=steps: shared.b.overlap(sessions, *steps))  # type: ignore[misc]
        assert results[0 if first == "decide" else 1] is (first == "decide") and shared.b.proof(run_id)["status"] == "cancelled"
        assert states(shared, run_id) == ["withdrawn"] and record(shared, order).state == ("confirmed" if first == "decide" else "pending")


def registered(shared: Lab, *orders: str) -> str:
    """The same as ``waiting``, without a model. These tests need many of them."""
    held = shared.start()
    step = shared.b.proof(held.run_id)["step"]

    async def write(sessions: Sessions) -> bool:
        assert (await register(shared.b, sessions, held, step, *orders)).asks
        return await approvals.ask(shared.b.execution(sessions, held), step)

    assert shared.b.hosted(write)
    return held.run_id


@pytest.mark.parametrize("first", ["one", "two"])
def test_the_last_of_two_decisions_wakes_the_run_exactly_once(shared: Lab, first: str) -> None:
    for _ in range(LAPS):
        one, two = number(), number()
        run_id = registered(shared, one, two)
        steps = [partial(deciding, shared, order=order) for order in ((one, two) if first == "one" else (two, one))]
        assert shared.b.hosted(lambda sessions, steps=steps: shared.b.overlap(sessions, *steps)) == (True, True)  # type: ignore[misc]
        proof = shared.b.proof(run_id)
        assert proof["status"] == "queued" and proof["events"].count("interaction.submitted") == 2


@pytest.mark.parametrize("first", ["decide", "wait"])
def test_a_decision_and_the_beginning_of_a_wait_see_each_other(shared: Lab, monkeypatch: pytest.MonkeyPatch, first: str) -> None:
    """Otherwise a Run could wait for ever for an answer that it already has."""
    add_wait = approvals.add_wait

    async def answer(sessions: Sessions, order: str) -> bool:
        async with sessions() as db, db.begin():
            return await deciding(shared, db, order)

    async def race(sessions: Sessions, held: Held, step: int, order: str) -> tuple[bool, bool]:
        await register(shared.b, sessions, held, step, order)
        execution = shared.b.execution(sessions, held)
        if first == "decide":
            async with sessions() as db, db.begin():
                agreed = await deciding(shared, db, order)
                other = asyncio.create_task(approvals.ask(execution, step))
                assert await shared.b.blocked(other)
            return agreed, await other
        late: list[asyncio.Task[bool]] = []

        async def slow(*args: Any) -> None:
            """Called with every lock of the wait held."""
            await add_wait(*args)
            late.append(asyncio.create_task(answer(sessions, order)))
            assert await shared.b.blocked(late[0])

        monkeypatch.setattr(approvals, "add_wait", slow)
        waits = await approvals.ask(execution, step)
        return await late[0], waits

    for _ in range(LAPS):
        order, held = number(), shared.start()
        step = shared.b.proof(held.run_id)["step"]
        agreed, waits = shared.b.hosted(lambda sessions, one=(held, step, order): race(sessions, *one))  # type: ignore[misc]
        assert agreed and waits is (first == "wait") and shared.b.proof(held.run_id)["status"] == ("queued" if waits else "running")


def test_a_wait_never_lasts_longer_than_an_approval(shared: Lab) -> None:
    shared.b.tools = banking(approvals=Desk(timedelta(seconds=90)), approval=True)
    order = number()
    run_id = registered(shared, order)
    wait = snapshot(shared, run_id).interaction
    assert wait is not None and wait.expires_at == record(shared, order).expires_at
    shared.b.tools = banking(approvals=Desk(timedelta(days=9)), approval=True)
    run_id = registered(shared, order := number())
    wait = snapshot(shared, run_id).interaction
    assert wait is not None and wait.expires_at < record(shared, order).expires_at - timedelta(days=7)


def test_an_approval_that_cannot_be_asked_for_registers_nothing(shared: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    order = number()
    held = shared.start([pay(number()), pay(order)])

    async def refuse(self: Desk, db: AsyncSession, proposal: Any) -> str:
        raise RuntimeError("The approval service has a problem")

    with monkeypatch.context() as patch:
        patch.setattr(Desk, "propose", refuse)
        assert shared.execute(held) == "ProgressError"
    assert shared.commands(held.run_id) == [] and shared.b.rows(held.run_id)["t_ai_run_tool_calls"] == [] and record(shared, order) is None
    assert shared.execute(shared.heir(held.run_id)) == "waiting_input" and record(shared, order).state == "pending"
