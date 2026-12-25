"""A cancelled Run whose action may have left ends from evidence, or at its cutoff, and never otherwise."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agent.journal import ProgressError
from api.db.db_models import User, UserCanvasVersion
from api.db.run_models import Run, RunCommand, RunEvent, RunTurn
from api.db.services.canvas_run_access import background_access
from api.run_platform import enquiry, ledger, settler
from api.run_platform.commands import Refused
from api.run_platform.enquiry import Enquiry, Lead, ask, end_turn, leads, take_turn
from api.run_platform.evidence import Finding
from api.run_platform.execution import Sessions
from api.run_platform.progress import advance
from api.run_platform.sending import Sending
from api.run_platform.settler import Clerk, Pace, Settler
from api.run_platform.settling import settle, testify, unfinished
from api.run_platform.tools import NO_TOOLS, Tools
from common.mcp_tool_call_conn import MCPToolCallSession
from tests.support.run_bench import banking
from tests.support.run_lab import Call, Lab, lab, losing, number, pay
from tests.support.run_wire import Fault

pytestmark = pytest.mark.integration

LAPS = 20
QUICK = Pace(busy=0.1, idle=0.1, avoid=0.5)


@pytest.fixture(scope="module")
def shared(tmp_path_factory: pytest.TempPathFactory, postgres_service: None) -> Iterator[Lab]:
    with lab(tmp_path_factory.mktemp("settling"), banking()) as value:
        value.b.serve(value.world.servers | {"bank": value.wire.url})
        yield value


@pytest.fixture(autouse=True)
def connected(shared: Lab, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with shared.connected(monkeypatch):
        yield


@pytest.fixture
def lost(shared: Lab, monkeypatch: pytest.MonkeyPatch) -> Callable[..., str]:
    """A cancelled Run whose executor died, after its permit or with the answer in its hands."""

    def one(order: str, *, sent: bool = True, cancel: bool = True, call: Call | None = None) -> str:
        held = shared.start([call or pay(order)])
        with monkeypatch.context() as patch:
            losing(patch, Sending, "_conclude" if sent else "_permit", done=not sent)
            assert shared.execute(held) == "ProgressError"
        assert not cancel or shared.b.cancel(held.run_id) == "cancel_requested"
        return held.run_id

    return one


def decide(shared: Lab, run_id: str) -> str:
    return shared.b.host(lambda db: settle(db, shared.b.generation, run_id))


def lead(shared: Lab, run_id: str) -> Lead | None:
    found = shared.b.host(lambda db: leads(db, shared.b.generation, limit=1000))
    return next((one for one in found if one.run_id == run_id), None)


def turn(shared: Lab, one: Lead, *, owner: str = "s-1", tools: Tools | None = None) -> Enquiry | None:
    tools = shared.b.tools if tools is None else tools
    return shared.b.host(lambda db: take_turn(db, shared.b.access, shared.b.generation, one, tools, owner=owner))


def last(shared: Lab, run_id: str) -> tuple[str, dict[str, Any]]:
    with shared.b.engine.connect() as reader:
        row = reader.execute(sa.select(RunEvent.kind, RunEvent.data).where(RunEvent.run_id == run_id).order_by(RunEvent.seq.desc()).limit(1)).one()
        return row.kind, row.data


def counted(applied: int = 0, not_applied: int = 0, unknown: int = 0) -> dict[str, int]:
    return {"applied": applied, "not_applied": not_applied, "unknown": unknown}


@asynccontextmanager
async def working_settler(shared: Lab, sessions: Sessions, tools: Tools | None = None, pace: Pace = QUICK) -> AsyncIterator[Settler]:
    leaving = asyncio.Event()
    value = Settler(Clerk(sessions, shared.b.generation, background_access, shared.b.tools if tools is None else tools), pace)
    task = asyncio.create_task(value.run(leaving))
    try:
        yield value
    finally:
        leaving.set()
        await asyncio.wait_for(task, 20)


async def terminal(shared: Lab, *run_ids: str, seconds: float = 20) -> None:
    for _ in range(int(seconds / 0.05)):
        if all(shared.b.run(run_id).terminal_at for run_id in run_ids):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("A cancelled Run did not end")


# What the executor that is still alive brings back after the cancellation, and what that proves.
ANSWERS: dict[str, tuple[Fault, str, str, dict[str, int]]] = {
    "carried out": ("held", "cancelled", "applied", counted(applied=1)),
    "turned down": ("refusing", "cancelled", "not_applied", counted(not_applied=1)),
}


@pytest.mark.parametrize("case", ANSWERS)
def test_an_answer_on_its_way_ends_the_cancellation(shared: Lab, case: str) -> None:
    fault, status, state, actions = ANSWERS[case]
    order, second = number(), number()
    shared.wire.fail(order, fault)
    held = shared.start([pay(order)], [pay(second)])
    asked = len(shared.world.records("asked"))

    async def cancelled(sessions: Sessions) -> None:
        running = asyncio.create_task(advance(sessions, shared.b.access, shared.b.generation, held, tools=shared.b.tools))
        await shared.wire.arrived(order)
        async with sessions() as db, db.begin():
            assert (await shared.b.cancelling(db, held.run_id)).status == "cancel_requested"
        async with sessions() as db, db.begin():
            assert await settle(db, shared.b.generation, held.run_id) == "waiting"
        # Nobody asks here, so that only the answer can be the reason.
        async with working_settler(shared, sessions, NO_TOOLS):
            shared.wire.release()
            with pytest.raises(ProgressError):
                await running
            await terminal(shared, held.run_id, seconds=5)

    shared.b.hosted(cancelled)
    proof = shared.b.proof(held.run_id)
    assert proof["status"] == status and last(shared, held.run_id) == ("run." + status, {"stage": "settled", "actions": actions})
    assert shared.commands(held.run_id)[0].state == state and proof["events"].count("run.cancel_requested") == 1
    # Neither the model nor the bank has heard of this Run again.
    assert len(shared.world.records("asked")) == asked + 1 and shared.wire.sent(order) == 1 and shared.wire.sent(second) == 0


def test_a_request_that_never_left_ends_the_cancellation(shared: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    """The connection breaks behind the permit, and the Run is cancelled at that moment."""
    order, permit = number(), Sending._permit
    held = shared.start([pay(order)])

    async def unplugged(self: Sending, arguments: dict[str, Any]) -> dict[str, Any]:
        allowed = await permit(self, arguments)
        await asyncio.to_thread(shared.wire.down)
        async with self._execution.sessions() as db, db.begin():
            assert (await shared.b.cancelling(db, held.run_id)).status == "cancel_requested"
        return allowed

    with monkeypatch.context() as patch:
        patch.setattr(Sending, "_permit", unplugged)
        try:
            shared.execute(held)
        finally:
            shared.wire.up()
    assert shared.sends(held.run_id) == [(1, "not_sent")] and shared.receipts(held.run_id) == []
    assert decide(shared, held.run_id) == "cancelled" and last(shared, held.run_id)[1] == {"stage": "settled", "actions": counted(not_applied=1)}
    shared.b.proof(held.run_id)
    # The number is free again.
    assert shared.execute(shared.start([pay(order)])) == "finished" and shared.counts(order) == (2, 1, 1, 1)


def test_a_lookup_ends_the_cancellation_without_the_graph(shared: Lab, lost: Callable[..., str], monkeypatch: pytest.MonkeyPatch) -> None:
    order = number()
    run_id, other = lost(order), lost("", call=("note", {"text": "x"}))
    # The bank knows a note by the command, because its declaration names no field of the document.
    command = shared.commands(other)[0].id
    asked, left = len(shared.world.records("asked")), len(shared.wire.left)
    monkeypatch.setattr("agent.canvas.Canvas.__init__", lambda *args, **kwargs: pytest.fail("The graph was loaded"))

    async def settled(sessions: Sessions) -> None:
        async with working_settler(shared, sessions):
            await terminal(shared, run_id, other)

    shared.b.hosted(settled)
    for one, key in ((run_id, order), (other, command)):
        assert shared.b.proof(one)["status"] == "cancelled" and last(shared, one)[1] == {"stage": "settled", "actions": counted(applied=1)}
        assert [receipt[:2] for receipt in shared.receipts(one)] == [("lookup", "applied")] and shared.looked(key) == 1
    assert len(shared.world.records("asked")) == asked and len(shared.wire.left) == left


# Nothing certain can be learned: the bank does not know it, does not answer, or answers with an error.
@pytest.mark.parametrize("silence", ["never found", "unanswered", "server error"])
def test_without_evidence_the_cutoff_ends_it_as_unknown(shared: Lab, lost: Callable[..., str], silence: str) -> None:
    order = number("hidden" if silence == "never found" else "A")
    if silence != "never found":
        shared.wire.fail("status:" + order, *(["unanswered" if silence == "unanswered" else "503"] * 50))
    run_id = lost(order)
    cutoff, version = shared.b.run(run_id).cancel_cutoff, shared.b.run(run_id).version

    async def waiting(sessions: Sessions) -> None:
        async with working_settler(shared, sessions):
            await asyncio.sleep(1.5)
        async with sessions() as db, db.begin():
            # Asking again changes nothing, and neither does a restarted settler.
            assert (await shared.b.cancelling(db, run_id)).status == "cancel_requested"
        async with working_settler(shared, sessions):
            await asyncio.sleep(0.5)
            now = shared.b.run(run_id)
            assert (now.status, now.cancel_cutoff, now.version) == ("cancel_requested", cutoff, version)
            shared.b.cut_off(run_id)
            await terminal(shared, run_id, seconds=5)

    shared.b.hosted(waiting)
    assert shared.end(run_id) == ("interrupted", "outcome_unknown") and last(shared, run_id)[1]["actions"] == counted(unknown=1)
    assert shared.b.proof(run_id)["events"].count("run.cancel_requested") == 1 and shared.commands(run_id)[0].state == "unknown"
    # Nobody else may do it again before a person has looked.
    later = shared.start([pay(order)])
    assert shared.execute(later) == "finished" and shared.wire.sent(order) == 1 and "not known whether" in shared.told(later.run_id)[0, 0].text


def test_a_contradiction_does_not_wait_for_the_cutoff(shared: Lab, lost: Callable[..., str]) -> None:
    run_id = lost(number(), sent=False)
    command = shared.commands(run_id)[0].id
    for finding in (Finding("not_applied", "response", "a"), Finding("applied", "lookup", "b", "P-1")):
        shared.b.host(lambda db, finding=finding: testify(db, shared.b.generation, command, finding))
        assert shared.commands(run_id)[0].state == "open"
    assert decide(shared, run_id) == "interrupted" and shared.commands(run_id)[0].state == "conflict"
    assert shared.end(run_id) == ("interrupted", "outcome_unknown") and last(shared, run_id)[1]["actions"] == counted(unknown=1)


def test_a_cancellation_says_what_has_already_happened(shared: Lab) -> None:
    """Everything is known here, so the cancellation ends at once and does not claim that nothing was sent."""
    order, second = number(), number()
    shared.wire.fail(second, "held")
    held = shared.start([pay(order)], [("look", {"n": 1})], [pay(second)])

    async def cancelled(sessions: Sessions) -> str:
        running = asyncio.create_task(advance(sessions, shared.b.access, shared.b.generation, held, tools=shared.b.tools))
        await shared.wire.arrived(second)
        async with sessions() as db, db.begin():
            # As if the second one had not been registered yet.
            await db.execute(sa.update(RunCommand).where(RunCommand.run_id == held.run_id, RunCommand.state == "open").values(state="applied", settled_at=sa.func.clock_timestamp()))
            status = str((await shared.b.cancelling(db, held.run_id)).status)
        shared.wire.release()
        with pytest.raises(ProgressError):
            await running
        return status

    assert shared.b.hosted(cancelled) == "cancelled"
    assert last(shared, held.run_id) == ("run.cancelled", {"stage": "settled", "actions": counted(applied=2)})
    quiet = shared.ready([pay(number())])
    assert shared.b.cancel(quiet) == "cancelled" and last(shared, quiet)[1] == {"stage": "no_dispatch"}


@pytest.mark.parametrize("first", ["evidence", "cutoff"])
def test_evidence_and_the_cutoff_agree_on_one_end(shared: Lab, lost: Callable[..., str], first: str) -> None:
    for _ in range(LAPS):
        run_id = lost(number(), sent=False)
        command = shared.commands(run_id)[0].id
        shared.b.cut_off(run_id)

        async def learn(db: AsyncSession, command: str = command) -> str:
            await testify(db, shared.b.generation, command, Finding("applied", "response", "p", "P-1"), 1)
            return "kept"

        async def end(db: AsyncSession, run_id: str = run_id) -> str:
            return await settle(db, shared.b.generation, run_id)

        steps = (learn, end) if first == "evidence" else (end, learn)
        results = shared.b.hosted(lambda sessions, steps=steps: shared.b.overlap(sessions, *steps))
        proof = shared.b.proof(run_id)
        assert set(results) == {"kept", "cancelled" if first == "evidence" else "interrupted"} and proof["status"] in results
        # Behind the end only the command learns the truth.
        assert shared.commands(run_id)[0].state == "applied" and last(shared, run_id)[1]["actions"] == (counted(applied=1) if first == "evidence" else counted(unknown=1))


def test_settlers_and_repeated_cancellations_do_not_disturb_each_other(shared: Lab, lost: Callable[..., str]) -> None:
    async def together(sessions: Sessions, run_id: str) -> list[str]:
        async def once(step: Callable[[AsyncSession], Any]) -> str:
            async with sessions() as db, db.begin():
                return str(getattr(result := await step(db), "status", result))

        steps = [lambda db: settle(db, shared.b.generation, run_id), lambda db: shared.b.cancelling(db, run_id)] * 3
        return list(await asyncio.gather(*(once(step) for step in steps)))

    for _ in range(LAPS):
        run_id = lost(number(), sent=False)
        cutoff = shared.b.run(run_id).cancel_cutoff
        shared.b.cut_off(run_id)
        results = shared.b.hosted(lambda sessions, run_id=run_id: together(sessions, run_id))
        if "interrupted" not in results:
            assert decide(shared, run_id) == "interrupted"
        proof = shared.b.proof(run_id)
        assert proof["events"].count("run.cancel_requested") == proof["events"].count("run.interrupted") == 1 and set(results) <= {"busy", "ended", "interrupted", "cancel_requested"}
        assert cutoff is not None and shared.b.run(run_id).cancel_cutoff == cutoff - timedelta(seconds=30)


def test_a_question_can_only_be_the_lookup_and_only_with_the_key(shared: Lab, lost: Callable[..., str], monkeypatch: pytest.MonkeyPatch) -> None:
    order = number()
    one = lead(shared, lost(order))
    assert one is not None and one.servers == {"bank"}
    mine = turn(shared, one)
    assert mine is not None and [question.key for question in mine.questions] == [{"order": order}]
    left = len(shared.wire.left)
    # A settler with a mistake in it: it calls the action with the very session and gate of the lookup.
    called: list[str] = []
    original = MCPToolCallSession.tool_call

    def mistaken(self: MCPToolCallSession, name: str, arguments: dict[str, Any], timeout: float) -> str:
        called.append(name)
        return original(self, "pay", {"order": order, "amount": 100}, timeout)

    with monkeypatch.context() as patch:
        patch.setattr(MCPToolCallSession, "tool_call", mistaken)
        assert shared.b.hosted(lambda sessions: ask(sessions, shared.b.generation, mine, mine.questions[0])) is None
    assert called == ["status"] and len(shared.wire.left) == left
    assert shared.b.hosted(lambda sessions: ask(sessions, shared.b.generation, mine, mine.questions[0])) == Finding("applied", "lookup", *_known(shared, order))


def _known(shared: Lab, order: str) -> tuple[str, str]:
    """The proof and the number of what the bank did."""
    reference = next(record["number"] for record in shared.world.records("effects") if record["key"] == order)
    return hashlib.sha256(json.dumps({"number": reference}).encode()).hexdigest(), reference


def test_only_one_settler_has_a_turn_and_never_beyond_the_cutoff(shared: Lab, lost: Callable[..., str], monkeypatch: pytest.MonkeyPatch) -> None:
    run_id = lost(number("hidden"))
    one = lead(shared, run_id)
    assert one is not None
    first = turn(shared, one, owner="s-1")
    assert first is not None and first.fence % 2 == 0 and turn(shared, one, owner="s-2") is None and lead(shared, run_id) is None
    lease, cutoff = shared.b.lease(run_id), shared.b.run(run_id).cancel_cutoff
    assert lease.owner == "s-1" and lease.until is not None and cutoff is not None and lease.until <= cutoff
    shared.b.host(lambda db: end_turn(db, shared.b.generation, first))
    shorter = shared.b.lease(run_id).until
    assert shorter is not None and shorter < lease.until
    # Whoever froze during its turn has lost it, and can no longer ask or give it back.
    shared.b.expire(run_id)
    second = turn(shared, one, owner="s-2")
    assert second is not None and second.fence > first.fence
    before, looked = shared.b.rows(run_id), len(shared.world.records("looked"))
    with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
        shared.b.hosted(lambda sessions: ask(sessions, shared.b.generation, first, first.questions[0]))
    shared.b.host(lambda db: end_turn(db, shared.b.generation, first))
    assert shared.b.rows(run_id) == before and len(shared.world.records("looked")) == looked
    # Shortly before the cutoff there is less time than a turn.
    shared.b.expire(run_id)
    monkeypatch.setattr(enquiry, "TURN", timedelta(hours=1))
    assert turn(shared, one, owner="s-3") is not None and shared.b.lease(run_id).until == cutoff
    shared.b.cut_off(run_id)
    assert turn(shared, one) is None and decide(shared, run_id) == "interrupted" and turn(shared, one) is None


@pytest.mark.parametrize("why", ["reason", "disabled", "withdrawn"])
def test_nobody_asks_for_a_person_without_the_right(shared: Lab, lost: Callable[..., str], why: str) -> None:
    order = number()
    run_id = lost(order, cancel=why != "reason")
    if why == "reason":
        shared.b.host(lambda db: _revoked(db, shared, run_id))
        assert lead(shared, run_id) is None
    revision = shared.target["revision"]
    if why == "disabled":
        shared.b.update(User, User.id == shared.b.owner, is_active=False)
    if why == "withdrawn":
        shared.b.update(UserCanvasVersion, UserCanvasVersion.id == revision, release=False)
    looked = len(shared.world.records("looked"))

    async def settled(sessions: Sessions) -> None:
        async with working_settler(shared, sessions):
            await asyncio.sleep(1.5)
            assert shared.b.run(run_id).status == "cancel_requested"
            shared.b.cut_off(run_id)
            await terminal(shared, run_id, seconds=5)

    try:
        shared.b.hosted(settled)
    finally:
        shared.b.update(User, User.id == shared.b.owner, is_active=True)
        shared.b.update(UserCanvasVersion, UserCanvasVersion.id == revision, release=True)
    assert len(shared.world.records("looked")) == looked and shared.end(run_id) == ("interrupted", "outcome_unknown")


async def _revoked(db: AsyncSession, shared: Lab, run_id: str) -> None:
    await ledger.authority(db, shared.b.generation, lock=True)
    run = await db.get_one(Run, run_id, with_for_update=True)
    await ledger.cancel(db, run, "governance:revoked", "revoked", None)


@pytest.mark.parametrize("change", ["account", "undeclared", "turn", "digest", "arguments"])
def test_a_question_that_cannot_be_proved_is_not_asked(shared: Lab, lost: Callable[..., str], change: str) -> None:
    order = number()
    run_id, tools = lost(order), shared.b.tools
    one = lead(shared, run_id)
    assert one is not None
    if change == "account":
        tools = banking(account="bank-2")
    elif change == "undeclared":
        tools = NO_TOOLS
    elif change == "digest":
        shared.b.update(RunTurn, RunTurn.run_id == run_id, digest="0" * 64)
    elif change == "turn":
        with shared.b.engine.begin() as db:
            document = db.scalar(sa.select(RunTurn.document).where(RunTurn.run_id == run_id))
            assert document is not None
            forged = document.replace(order, number())
            db.execute(sa.update(RunTurn).where(RunTurn.run_id == run_id).values(document=forged, digest=enquiry.text_digest(forged)))
    else:
        shared.b.update(RunCommand, RunCommand.run_id == run_id, args_digest="0" * 64)
    mine = turn(shared, one, tools=tools)
    assert mine is not None and list(mine.questions) == []
    shared.b.cut_off(run_id)
    assert decide(shared, run_id) == "interrupted"


def test_late_evidence_corrects_the_command_and_nothing_else(shared: Lab, lost: Callable[..., str]) -> None:
    applied, refused, twice = number(), number(), number()
    runs = {order: lost(order, sent=False) for order in (applied, refused, twice)}
    for run_id in runs.values():
        shared.b.cut_off(run_id)
        assert decide(shared, run_id) == "interrupted"
    before = {run_id: shared.b.rows(run_id) for run_id in runs.values()}

    def learn(order: str, *findings: Finding) -> str:
        command = shared.commands(runs[order])[0].id
        for finding in findings:
            shared.b.host(lambda db, finding=finding: testify(db, shared.b.generation, command, finding, 1))
        return str(shared.commands(runs[order])[0].state)

    yes, no = Finding("applied", "response", "a", "P-1"), Finding("not_applied", "response", "b")
    assert (learn(applied, yes), learn(refused, no), learn(twice, yes, no)) == ("applied", "not_applied", "conflict")
    for run_id in runs.values():
        after = shared.b.rows(run_id)
        assert {name for name in after if after[name] != before[run_id][name]} == {"t_ai_run_commands", "t_ai_run_receipts", "sends"}
        assert shared.end(run_id) == ("interrupted", "outcome_unknown")
    # What the bank has turned down may be tried again. What it has done, or may have done, may not.
    assert shared.execute(shared.start([pay(refused)])) == "finished" and shared.counts(refused)[1:] == (1, 1, 1)
    assert shared.execute(shared.start([pay(applied)])) == "finished" and shared.wire.sent(applied) == 0
    assert shared.execute(shared.start([pay(twice)])) == "finished" and shared.wire.sent(twice) == 0


def test_a_silent_receiver_holds_up_nobody_else(shared: Lab, lost: Callable[..., str]) -> None:
    """More questions than one receiver may keep waiting, and one Run that needs only a decision."""
    silent = [number("hidden") for _ in range(8)]
    for order in silent:
        shared.wire.fail("status:" + order, *["held"] * 20)
    stuck, due = [lost(order) for order in silent], lost(number(), sent=False)
    shared.b.cut_off(due)

    async def settled(sessions: Sessions) -> float:
        loop, pace = asyncio.get_running_loop(), replace(QUICK, per_server=4)
        async with working_settler(shared, sessions, pace=pace) as mine:
            started = loop.time()
            await terminal(shared, due, seconds=5)
            took = loop.time() - started
            assert len(mine._asking) <= 4
            for run_id in stuck:
                shared.b.cut_off(run_id)
            await terminal(shared, *stuck, seconds=5)
            shared.wire.release()
        return took

    print("decided after", round(shared.b.hosted(settled), 2))
    assert {shared.end(run_id) for run_id in stuck} == {("interrupted", "outcome_unknown")}


def test_a_broken_run_does_not_stop_a_settler(shared: Lab, lost: Callable[..., str], monkeypatch: pytest.MonkeyPatch) -> None:
    broken, healthy = lost(number()), lost(number())
    original = settler.take_turn

    async def failing(db: AsyncSession, access: Any, generation: str, one: Lead, *args: Any, **kwargs: Any) -> Any:
        if one.run_id == broken:
            raise KeyError("synthetic")
        return await original(db, access, generation, one, *args, **kwargs)

    monkeypatch.setattr(settler, "take_turn", failing)

    async def settled(sessions: Sessions) -> None:
        async with working_settler(shared, sessions):
            await terminal(shared, healthy, seconds=10)
            shared.b.cut_off(broken)
            await terminal(shared, broken, seconds=5)

    shared.b.hosted(settled)
    assert shared.end(healthy)[0] == "cancelled" and shared.end(broken) == ("interrupted", "outcome_unknown")


def test_a_cancelled_run_that_sent_something_shows_it(shared: Lab, lost: Callable[..., str]) -> None:
    order = number()
    run_id = lost(order)
    view = shared.b.host(lambda db: ledger.read_actions(db, shared.b.access, shared.b.generation, run_id))
    assert [(one.operation, one.state, one.sent, one.reference) for one in view] == [("pay", "open", True, None)]
    assert "bank-1" not in repr(view) and order not in repr(view)
    shared.b.hosted(lambda sessions: _until_settled(shared, sessions, run_id))
    (one,) = shared.b.host(lambda db: ledger.read_actions(db, shared.b.access, shared.b.generation, run_id))
    assert (one.state, one.reference) == ("applied", _known(shared, order)[1])
    with shared.b.neighbour() as stranger, pytest.raises(Refused, match="RUN_NOT_FOUND"):
        stranger.host(lambda db: ledger.read_actions(db, stranger.access, stranger.generation, run_id))


async def _until_settled(shared: Lab, sessions: Sessions, *run_ids: str) -> None:
    async with working_settler(shared, sessions):
        await terminal(shared, *run_ids)


def test_a_replaced_generation_decides_nothing(shared: Lab, lost: Callable[..., str]) -> None:
    run_id = lost(number(), sent=False)
    command = shared.commands(run_id)[0].id
    shared.b.cut_off(run_id)
    before = shared.b.rows(run_id)
    steps: list[Callable[[AsyncSession], Any]] = [
        lambda db: settle(db, "older", run_id),
        lambda db: unfinished(db, "older", limit=10),
        lambda db: leads(db, "older", limit=10),
        lambda db: testify(db, "older", command, Finding("applied", "response", "p", "P-1")),
    ]
    for step in steps:
        with pytest.raises(Refused):
            shared.b.host(step)
    assert shared.b.rows(run_id) == before


def test_all_actions_of_a_batch_are_settled_together(shared: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    """One is done, one is turned down, one is lost, and one was never allowed to leave."""
    done, lost_one, kept = number(), number("hidden"), number()
    held = shared.start([pay(done), pay(number("refused")), pay(lost_one), pay(kept)])
    permits, permit = 0, Sending._permit

    async def three(self: Sending, arguments: dict[str, Any]) -> dict[str, Any]:
        nonlocal permits
        if arguments["order"] == kept:
            await asyncio.sleep(3600)
        permits += 1
        return await permit(self, arguments)

    async def cancelled(sessions: Sessions) -> None:
        running = asyncio.create_task(advance(sessions, shared.b.access, shared.b.generation, held, tools=shared.b.tools))
        await shared.wire.arrived(lost_one)
        for _ in range(400):
            if sum(row.state in ("applied", "not_applied") for row in shared.commands(held.run_id)) == 2:
                break
            await asyncio.sleep(0.05)
        async with sessions() as db, db.begin():
            assert (await shared.b.cancelling(db, held.run_id)).status == "cancel_requested"
        # What had no permit is given up at once, and its number is free.
        assert sorted(row.state for row in shared.commands(held.run_id)) == ["applied", "not_applied", "open", "withdrawn"]
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)

    shared.wire.fail(lost_one, "held")
    with monkeypatch.context() as patch:
        patch.setattr(Sending, "_permit", three)
        shared.b.hosted(cancelled)
    assert permits == 3 and decide(shared, held.run_id) == "waiting"
    shared.b.cut_off(held.run_id)
    assert decide(shared, held.run_id) == "interrupted" and last(shared, held.run_id)[1] == {"code": "outcome_unknown", "actions": counted(1, 1, 1)}
    assert shared.execute(shared.start([pay(kept)])) == "finished" and shared.wire.sent(kept) == 1
