"""Lost answers, cancellations and two Runs for one document, all at the same time. Each is harmless alone."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import suppress
from datetime import UTC, timedelta
from functools import partial
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from agent.journal import ProgressError
from api.db.db_models import User
from api.db.run_models import RunIssuer, RunRequest, RunToolCall
from api.run_platform import maintenance, turns
from api.run_platform.execution import Sessions
from api.run_platform.lease import Held
from api.run_platform.progress import advance
from api.run_platform.sending import Sending
from api.run_platform.settling import settle
from api.utils.web_session import SessionLoginManager, new_session_marker, session_id
from tests.support.run_admission import FIXTURE, GENER, Lab, cancel_binding, check, lose
from tests.support.run_admission import lab as lab
from tests.support.run_admission import pair_lab as pair_lab
from tests.support.run_admission_faults import state
from tests.support.run_bench import banking
from tests.support.run_lab import Lab as World
from tests.support.run_lab import lab as world
from tests.support.run_lab import losing, number, pay, pay_later, terminal, working_settler

pytestmark = pytest.mark.integration

LAPS = 20
NOTHING, ALLOWED, ONCE = (0, 0, 0, 0), (1, 0, 0, 0), (1, 1, 1, 1)


@pytest.fixture(scope="module")
def shared(tmp_path_factory: pytest.TempPathFactory, postgres_service: None) -> Iterator[World]:
    with world(tmp_path_factory.mktemp("crossings"), banking()) as value:
        value.b.serve(value.world.servers | {"bank": value.wire.url})
        yield value


# Lost answers, a cancellation on its way, and a change of the world around it. One API server and
# one conversation each. Everything a client knows is its ticket.


def _other_page(lab: Lab, run_id: str) -> None:
    other = lab.b.reserve(cancel_binding(run_id))
    assert check(lab.b.send(other, run_id=run_id, body={"reason_code": "superseded"}), 202)["run"]["status"] == "cancel_requested"


def _midnight(lab: Lab, run_id: str) -> None:
    """The test has begun twenty seconds before it."""
    lab.shift.value += 21
    lab.host(lambda db: maintenance.advance_day(db, GENER))


def _withdrawn(lab: Lab, run_id: str) -> None:
    with lab.engine.begin() as db:
        db.execute(sa.text("UPDATE test_controls SET active=false WHERE agent=:id AND role='admin'"), {"id": lab.agent})


def _signed_in_again(lab: Lab, run_id: str) -> None:
    fresh = new_session_marker()
    with Session(lab.engine) as db, db.begin():
        db.get_one(User, lab.owner).access_token = fresh
    check(lab.b.read(run_id), 401)
    token = SessionLoginManager(lab.options["jwt"], token_url="/unused").create_access_token(data={"sub": lab.owner, "jti": session_id(fresh)})
    lab.hide(token)
    lab.a.tokens["owner"] = lab.b.tokens["owner"] = token


CHANGES: dict[str, Callable[[Lab, str], None]] = {"another page": _other_page, "midnight": _midnight, "withdrawn": _withdrawn, "new session": _signed_in_again}


@pytest.fixture
def restored(lab: Lab) -> Iterator[None]:
    tokens = [(server, dict(server.tokens)) for server in (lab.a, lab.b)]
    yield
    lab.shift.value = 0
    for server, before in tokens:
        server.tokens = before
    with Session(lab.engine) as db, db.begin():
        db.get_one(User, lab.owner).access_token = lab.people["owner"][1]
    lab.host(lambda db: maintenance.advance_day(db, GENER))


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("lost", ["registration", "answer", "both"])
def test_a_lost_cancellation_keeps_its_key_and_its_cutoff(lab: Lab, restored: None, lost: str, change: str) -> None:
    if change == "midnight":
        with Session(lab.engine) as db, db.begin():
            now = db.scalars(sa.select(sa.func.clock_timestamp(type_=sa.DateTime(timezone=True)))).one().astimezone(UTC)
            db.get_one(RunIssuer, 1).open_day = now.date() - timedelta(days=1)
        lab.shift.value = int((now.replace(hour=0, minute=0, second=0, microsecond=0) - now).total_seconds()) - 20
    role = "admin" if change == "withdrawn" else "owner"
    run = lab.create()
    run_id, binding = run["id"], cancel_binding(run["id"])
    lab.permitted(run_id)
    waiting = lab.message("session", run["thread_id"])
    queued = lab.b.reserve(waiting)
    ticket = lab.a.ticket(role)
    if lost == "answer":
        key = check(lab.a.register(binding, role=role, ticket=ticket), 201) | {"ticket": ticket}
    else:
        lose(lab, "registration", lambda: lab.a.call("/request-keys", key=ticket, body=binding, role=role, timeout=0.55))
        key = check(lab.b.register(binding, role=role, ticket=ticket), 200) | {"ticket": ticket}
    if lost == "registration":
        assert check(lab.a.send(key, role=role, run_id=run_id), 202)["run"]["status"] == "cancel_requested"
    else:
        lose(lab, "answer", lambda: lab.a.send(key, role=role, run_id=run_id, timeout=0.55))
    before, receipt = lab.proof(run_id), state(lab, key["request_ref"])
    assert before["status"] == "cancel_requested" and before["cutoff"] - before["intent"] == timedelta(seconds=30)

    def same(*, more: int = 0) -> None:
        current = lab.proof(run_id)
        assert len(current["receipts"]) == len(before["receipts"]) + more
        assert current | {"receipts": before["receipts"]} == before
        now = state(lab, key["request_ref"])
        assert now | {"db_time": receipt["db_time"]} == receipt

    CHANGES[change](lab, run_id)
    more = change == "another page"
    same(more=more)
    if change == "withdrawn":
        # Who may no longer ask learns nothing, and what was asked for stays.
        for original in (True, False):
            check(lab.b.lookup(key, role=role, original=original), 404)
        check(lab.b.send(key, role=role, run_id=run_id), 404)
    else:
        assert check(lab.b.lookup(key, original=True), 200)["status"] == "accepted"
        assert check(lab.b.send(key, run_id=run_id), 202)["run"]["status"] == "cancel_requested"
        check(lab.a.send(key, run_id=run_id, body={"reason_code": "superseded"}), 409, "IDEMPOTENCY_KEY_REUSED")
        # A new intent, with an observation from the past or the future, changes nothing either.
        for observed in (1, 99):
            check(lab.a.send(lab.b.reserve(binding), run_id=run_id, body={"reason_code": "user_requested", "observed_run_version": observed}), 202)
        more += 2
    same(more=more)
    # The conversation is taken until somebody has found out, and the refusal costs no key.
    check(lab.a.send(queued, body=lab.create_body(waiting)), 409, "RUN_STATE_CONFLICT")
    check(lab.b.send(lab.a.reserve({"operation": "retry", "run_id": run_id}), body=FIXTURE["retry"], run_id=run_id), 409, "RUN_STATE_CONFLICT")
    assert lab.host(lambda db: settle(db, GENER, run_id)) == "waiting"
    same(more=more)
    lab.shift.value += 31
    assert [lab.host(lambda db: settle(db, GENER, run_id)) for _ in range(2)] == ["interrupted", "ended"]
    after = lab.proof(run_id)
    assert (after["status"], after["intent"], after["cutoff"]) == ("interrupted", before["intent"], before["cutoff"])
    assert after["events"] == [*before["events"], "run.interrupted"] and after["events"].count("run.cancel_requested") == 1
    if change != "withdrawn":
        assert check(lab.a.send(key, run_id=run_id), 200)["run"]["status"] == "interrupted"
        check(lab.a.send(key, run_id=run_id, body={"reason_code": "superseded"}), 409, "IDEMPOTENCY_KEY_REUSED")
    check(lab.b.send(queued, body=lab.create_body(waiting)), 202)
    # A key that is over is over, whatever comes with it.
    with Session(lab.engine) as db, db.begin():
        old = db.get_one(RunRequest, key["request_ref"])
        old.replay_until = old.issued_at
        old.issued_at = old.replay_until - timedelta(days=1)
        old.first_until, old.accepted_at = old.issued_at + timedelta(minutes=10), old.issued_at + timedelta(seconds=15)
    for body in (None, {"reason_code": "superseded"}):
        check(lab.b.send(key, role=role, run_id=run_id, body=body), *((404,) if change == "withdrawn" else (410, "REQUEST_KEY_CLOSED")))
    assert lab.proof(run_id) | {"receipts": after["receipts"]} == after


# Two Runs for one document. Permits, requests on the wire, requests at the bank and effects are
# counted at four places that do not know of each other.


@pytest.fixture
def connected(shared: World, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with shared.connected(monkeypatch):
        yield


# How far the first Run had got, what that has caused, how it ends when it is cancelled, and what
# the other Run hears about it.
STAGES: dict[str, tuple[tuple[int, int, int, int], str, str, str]] = {
    "registered": (NOTHING, "cancelled", "withdrawn", "ended without carrying it out"),
    "permitted": (ALLOWED, "interrupted", "unknown", "not known whether"),
    "carried out": (ONCE, "cancelled", "applied", "already carried out"),
}


def stopped(shared: World, monkeypatch: pytest.MonkeyPatch, order: str, stage: str) -> Held:
    """A Run whose executor has died at this stage of its only payment."""
    held = shared.start([pay(order)])
    with monkeypatch.context() as patch:
        losing(patch, Sending, "_conclude" if stage == "carried out" else "_permit", done=stage == "permitted")
        assert shared.execute(held) == "ProgressError"
    return held


def watching(shared: World, run_id: str) -> bool:
    with shared.b.engine.connect() as reader:
        roles = sa.select(sa.func.count()).select_from(RunToolCall).where(RunToolCall.run_id == run_id, RunToolCall.role == "observer")
        return bool(reader.scalar(roles))


@pytest.mark.usefixtures("connected")
@pytest.mark.parametrize("leaves", ["issuer", "observer", "issuer first", "observer first"])
@pytest.mark.parametrize("stage", STAGES)
def test_who_leaves_makes_no_difference_to_the_other(shared: World, monkeypatch: pytest.MonkeyPatch, stage: str, leaves: str) -> None:
    order, own = number(), number()
    issuer = stopped(shared, monkeypatch, order, stage)
    observer = shared.start([pay(own), pay(order)])
    counts, end, found, text = STAGES[stage]
    monkeypatch.setattr(turns, "OBSERVE", 30.0)

    async def leave(sessions: Sessions, held: Held) -> str:
        async with sessions() as db, db.begin():
            return str((await shared.b.cancelling(db, held.run_id)).status)

    async def both(sessions: Sessions) -> None:
        running = asyncio.create_task(advance(sessions, shared.b.access, shared.b.generation, observer, tools=shared.b.tools))
        # Its own payment is done, and it waits for the outcome of the other.
        for _ in range(400):
            if watching(shared, observer.run_id) and shared.receipts(observer.run_id):
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.2)
        assert not running.done()
        going = {"issuer": [issuer], "observer": [observer], "issuer first": [issuer, observer], "observer first": [observer, issuer]}[leaves]
        async with working_settler(shared, sessions):
            for held in going:
                status = await leave(sessions, held)
                assert status == ("cancelled" if held is observer or stage == "registered" else "cancel_requested")
            if issuer in going and stage == "permitted":
                shared.b.cut_off(issuer.run_id)
            await terminal(shared, *(held.run_id for held in going))
            if observer in going:
                with pytest.raises(ProgressError):
                    await running
            else:
                assert await running == "finished"

    shared.b.hosted(both)
    assert shared.counts(own) == ONCE and shared.counts(order) == counts
    assert [row.state for row in shared.commands(observer.run_id)] == ["applied"]
    if leaves == "observer":
        # The one that is responsible goes on as if nobody had ever watched.
        assert shared.b.proof(observer.run_id)["status"] == "cancelled" and [row.state for row in shared.commands(issuer.run_id)] == ["open"]
        result = shared.execute(shared.heir(issuer.run_id))
        assert (result, shared.counts(order)) == {"registered": ("finished", ONCE), "permitted": ("OutcomeUnknown", ALLOWED), "carried out": ("finished", ONCE)}[stage]
        return
    assert shared.end(issuer.run_id)[0] == end and [row.state for row in shared.commands(issuer.run_id)] == [found]
    if leaves == "issuer":
        assert text in shared.told(observer.run_id)[0, 1].text
    # Nothing is inherited. Only a new Run can take a number that is free again.
    later = shared.start([pay(order)])
    monkeypatch.setattr(turns, "OBSERVE", 1.0)
    assert shared.execute(later) == "finished"
    assert shared.counts(order) == (ONCE if stage == "registered" else counts)
    assert [row.state for row in shared.commands(later.run_id)] == (["applied"] if stage == "registered" else [])


@pytest.mark.usefixtures("connected")
def test_a_late_answer_reaches_neither_the_end_nor_the_other_run(shared: World, monkeypatch: pytest.MonkeyPatch) -> None:
    order = number()
    shared.wire.fail(order, "held")
    shared.wire.fail("status:" + order, *["503"] * 50)
    issuer, observer = shared.start([pay(order)]), shared.start([pay(order)])
    monkeypatch.setattr(turns, "OBSERVE", 30.0)

    async def late(sessions: Sessions) -> dict[str, list[Any]]:
        def run(held: Held) -> asyncio.Task[str]:
            return asyncio.create_task(advance(sessions, shared.b.access, shared.b.generation, held, tools=shared.b.tools))

        old = run(issuer)
        await shared.wire.arrived(order)
        other = run(observer)
        async with working_settler(shared, sessions):
            async with sessions() as db, db.begin():
                await shared.b.cancelling(db, issuer.run_id)
            shared.b.cut_off(issuer.run_id)
            await terminal(shared, issuer.run_id)
            assert await other == "finished"
            told = {held.run_id: shared.b.rows(held.run_id) for held in (issuer, observer)}
            shared.wire.release()
            with suppress(ProgressError):
                await old
            for _ in range(100):
                if shared.commands(issuer.run_id)[0].state == "applied":
                    break
                await asyncio.sleep(0.05)
        return told

    before = shared.b.hosted(late)
    assert shared.b.rows(observer.run_id) == before[observer.run_id] and "not known whether" in shared.told(observer.run_id)[0, 0].text
    assert shared.end(issuer.run_id) == ("interrupted", "outcome_unknown") and shared.counts(order) == ONCE
    changed = {table for table, rows in shared.b.rows(issuer.run_id).items() if rows != before[issuer.run_id][table]}
    assert changed == {"t_ai_run_commands", "t_ai_run_receipts", "sends"} and shared.commands(issuer.run_id)[0].state == "applied"


@pytest.mark.usefixtures("connected")
@pytest.mark.parametrize("permitted", [False, True])
def test_two_runs_that_wait_for_each_other_can_both_leave(shared: World, permitted: bool) -> None:
    """Each is responsible for one document and watches the other. Both leave at once, in both orders."""

    async def cross(sessions: Sessions, runs: list[Held], documents: tuple[str, str]) -> list[tuple[Any, Any]]:
        for place, orders in enumerate((documents, documents[::-1])):
            for held, order in zip(runs, orders, strict=True):
                await pay_later(shared.b, sessions, held, order, turn=place, permit=permitted and not place)
        if documents[0] > documents[1]:
            runs = runs[::-1]
        statuses = [await shared.b.overlap(sessions, *(partial(shared.b.cancelling, run_id=held.run_id) for held in runs))]
        if permitted:
            for held in runs:
                shared.b.cut_off(held.run_id)
            statuses.append(await shared.b.overlap(sessions, *(partial(settle, generation=shared.b.generation, run_id=held.run_id) for held in runs)))
        return statuses

    end, found, counts = (("interrupted", "outcome_unknown"), "unknown", ALLOWED) if permitted else (("cancelled", None), "withdrawn", NOTHING)
    for _ in range(LAPS):
        runs, documents = [shared.start(), shared.start()], (number(), number())
        asked, *settled = shared.b.hosted(lambda sessions, runs=runs, documents=documents: cross(sessions, runs, documents))
        assert {one.status for one in asked} == {"cancel_requested" if permitted else "cancelled"} and settled == [("interrupted",) * 2] * permitted
        for held in runs:
            assert shared.end(held.run_id) == end and [row.state for row in shared.commands(held.run_id)] == [found]
        assert [shared.counts(order) for order in documents] == [counts, counts]
