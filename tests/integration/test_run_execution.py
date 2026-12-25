"""Who may execute a Run, who ends it, and that nobody else can change anything."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterator
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agent.journal import ENGINE, CallResult, ProgressUnreadable, ToolRequest
from api.db.db_models import User, UserCanvasVersion
from api.db.run_models import CanvasScope, Run, RunIssuer, RunLease
from api.db.services.canvas_run_access import background_access
from api.run_platform import lease, maintenance
from api.run_platform.commands import Refused
from api.run_platform.endings import finish, withdraw
from api.run_platform.lease import MAX_TAKEOVERS, Held, candidates, give_back, interrupt, renew, take, take_over
from api.run_platform.ledger import read_events
from api.run_platform.progress import PostgresJournal, Sessions, load
from tests.support.run_bench import ANSWER, END, PRIVATE, SAY, Bench, bench, small
from tests.support.run_progress_host import AGAIN, LEFT, RIGHT, flow, refused

pytestmark = pytest.mark.integration

LAPS = 20
FORMS = {LEFT: {"name": "synthetic-left"}, RIGHT: {"name": "synthetic-right"}}


@pytest.fixture(scope="module")
def shared(tmp_path_factory: pytest.TempPathFactory, postgres_service: None) -> Iterator[Bench]:
    with bench(tmp_path_factory.mktemp("execution")) as value:
        yield value


@pytest.fixture
def target(shared: Bench) -> dict[str, Any]:
    return shared.canvas(small())


def finished(b: Bench, held: Held, error: str | None = None) -> None:
    b.host(lambda db: finish(db, b.access, b.generation, held, error=error))


def writes(b: Bench, held: Held, step: int) -> dict[str, Callable[[Sessions], Awaitable[Any]]]:
    """Everything an executor can commit, as if it still owned the Run."""

    def alone(call: Callable[[AsyncSession], Awaitable[Any]]) -> Callable[[Sessions], Awaitable[Any]]:
        async def commit(sessions: Sessions) -> Any:
            async with sessions() as db, db.begin():
                return await call(db)

        return commit

    def journal(sessions: Sessions) -> PostgresJournal:
        return PostgresJournal(b.execution(sessions, held), flow())

    async def read() -> CallResult:
        return CallResult("text", "late")

    return {
        "boundary": lambda sessions: journal(sessions).boundary(step + 1, "{}"),
        "pause": lambda sessions: journal(sessions).pause(step + 1, "{}", (AGAIN,)),
        "result": lambda sessions: journal(sessions).result(step, SAY, "{}"),
        "turn": lambda sessions: journal(sessions).turn(step, SAY, 0, "{}", ()),
        "perform": lambda sessions: journal(sessions).perform(ToolRequest(step, SAY, 0, 0, None, {}, None, lambda result: "{}"), read),
        "load": alone(lambda db: load(db, b.access, b.generation, held)),
        "renew": alone(lambda db: renew(db, b.access, b.generation, held)),
        "finish": alone(lambda db: finish(db, b.access, b.generation, held)),
        "fail": alone(lambda db: finish(db, b.access, b.generation, held, error="workflow_failed")),
        "interrupt": alone(lambda db: interrupt(db, b.generation, held, "progress_unreadable")),
        "give_back": alone(lambda db: give_back(db, b.generation, held)),
    }


def powerless(b: Bench, held: Held, step: int) -> None:
    before = b.rows(held.run_id)

    async def attempt(sessions: Sessions) -> None:
        for name, write in writes(b, held, step).items():
            with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
                await write(sessions)
            assert b.rows(held.run_id) == before, name

    b.hosted(attempt)


def test_only_one_of_two_hosts_gets_a_run(shared: Bench, target: dict[str, Any]) -> None:
    async def compete(sessions: Sessions) -> None:
        for lap in range(LAPS):
            candidate = found[lap]

            def claim(owner: str, candidate: Any = candidate) -> Callable[[AsyncSession], Awaitable[Held | None]]:
                return lambda db: take(db, shared.access, shared.generation, candidate, owner=owner)

            if lap % 2:
                won, lost = await shared.overlap(sessions, claim("first"), claim("second"))
                # It does not even wait. Another candidate may be free.
                assert isinstance(won, Held) and lost is None

            async def attempt(owner: str, claim: Any = claim) -> Any:
                try:
                    async with sessions() as db, db.begin():
                        return await claim(owner)(db)
                except Refused as refusal:
                    return refusal.code

            results = await asyncio.gather(*(attempt(f"host-{number}") for number in range(4)))
            winners = [result for result in results if isinstance(result, Held)]
            assert len(winners) == (0 if lap % 2 else 1) and {*results} - {*winners} <= {None, "RUN_STATE_CONFLICT"}

    runs = [shared.start(target) for _ in range(LAPS)]
    everything = {one.run_id: one for one in shared.host(lambda db: candidates(db, shared.generation, limit=1000))}
    found = [everything[run_id] for run_id in runs]
    shared.hosted(compete)
    for run_id in runs:
        proof = shared.proof(run_id)
        assert proof["fence"] == 1 and proof["events"] == ["run.accepted", "run.queued", "run.started"]
        assert shared.lease(run_id).engine == ENGINE


@pytest.mark.parametrize("reverse", [False, True])
def test_renewal_and_takeover_exclude_each_other(shared: Bench, target: dict[str, Any], reverse: bool) -> None:
    async def compete(sessions: Sessions) -> None:
        for held in holders:

            def keep(db: AsyncSession, held: Held = held) -> Awaitable[None]:
                return renew(db, shared.access, shared.generation, held)

            def seize(db: AsyncSession, held: Held = held) -> Awaitable[Held | None]:
                return take_over(db, shared.access, shared.generation, held.run_id, expected_fence=held.fence, owner="next")

            if reverse:
                shared.expire(held.run_id)
                new, late = await shared.overlap(sessions, seize, keep)
                assert new == Held(held.run_id, held.fence + 2) and late == "RUN_STATE_CONFLICT"
            else:
                _, new = await shared.overlap(sessions, keep, seize)
                assert new == "RUN_STATE_CONFLICT"

    holders = [shared.take(shared.start(target)) for _ in range(LAPS)]
    shared.hosted(compete)
    for held in holders:
        proof = shared.proof(held.run_id)
        assert (proof["fence"], proof["takeovers"]) == ((3, 1) if reverse else (1, 0))
        # Neither of them is a public event.
        assert proof["events"][-1] == "run.started"


def test_an_old_executor_changes_nothing(shared: Bench, target: dict[str, Any]) -> None:
    held = shared.through(target)
    step = shared.proof(held.run_id)["step"]
    shared.expire(held.run_id)
    # Nobody has taken over. The lease is gone nevertheless.
    powerless(shared, held, step)
    current = shared.take(held.run_id, owner="next")
    powerless(shared, held, step)
    # Also a fence that has never been given to anyone.
    powerless(shared, Held(held.run_id, current.fence + 2), step)
    finished(shared, current)
    powerless(shared, held, step)
    powerless(shared, current, step)
    assert shared.proof(held.run_id)["answer"] == ANSWER


@pytest.mark.parametrize("name", ["boundary", "result", "turn", "perform", "renew", "finish", "give_back"])
def test_a_lease_that_ends_while_waiting_for_the_lock_is_refused(shared: Bench, target: dict[str, Any], name: str) -> None:
    held = shared.take(shared.start(target), lease=timedelta(seconds=1.5))
    until = shared.lease(held.run_id).until
    before = shared.rows(held.run_id)

    async def cross(sessions: Sessions) -> str:
        async with sessions() as db, db.begin():
            await db.get(Run, held.run_id, with_for_update=True)
            late = asyncio.create_task(writes(shared, held, 0)[name](sessions))
            # The lease was still valid when it began to wait.
            assert await shared.blocked(late) and await db.scalar(sa.select(sa.func.clock_timestamp())) < until
            await db.execute(sa.text("SELECT pg_sleep(greatest(0, extract(epoch FROM CAST(:until AS timestamptz) - clock_timestamp())))"), {"until": until})
        with pytest.raises(Refused) as refusal:
            await late
        return refusal.value.code

    assert shared.hosted(cross) == "RUN_STATE_CONFLICT"
    assert shared.rows(held.run_id) == before


@pytest.mark.parametrize("reverse", [False, True])
def test_cancel_and_finish_leave_one_end(shared: Bench, target: dict[str, Any], reverse: bool) -> None:
    async def compete(sessions: Sessions) -> None:
        for held in holders:

            def end(db: AsyncSession, held: Held = held) -> Awaitable[None]:
                return finish(db, shared.access, shared.generation, held)

            def stop(db: AsyncSession, held: Held = held) -> Awaitable[Any]:
                return shared.cancelling(db, held.run_id)

            one, other = await shared.overlap(sessions, *((stop, end) if reverse else (end, stop)))
            if reverse:
                assert one.status == "cancelled" and other == "RUN_STATE_CONFLICT"
            else:
                # The caller learns who has won.
                assert one is None and other.status == "completed"

    holders = [shared.through(target) for _ in range(LAPS)]
    shared.hosted(compete)
    for held in holders:
        proof = shared.proof(held.run_id)
        if reverse:
            assert proof["status"] == "cancelled" and proof["events"][-2:] == ["run.cancel_requested", "run.cancelled"]
            assert proof["answer"] is None and proof["reason"] == "user_requested"
        else:
            assert proof["status"] == "completed" and proof["answer"] == ANSWER
    powerless(shared, holders[0], shared.proof(holders[0].run_id)["step"])


@pytest.mark.parametrize("reverse", [False, True])
def test_cancel_and_claim_never_deadlock(shared: Bench, target: dict[str, Any], reverse: bool) -> None:
    async def compete(sessions: Sessions) -> None:
        for run_id in runs:

            def claim(db: AsyncSession, run_id: str = run_id) -> Awaitable[Held | None]:
                return take(db, shared.access, shared.generation, found[run_id], owner="host")

            def stop(db: AsyncSession, run_id: str = run_id) -> Awaitable[Any]:
                return shared.cancelling(db, run_id)

            one, other = await shared.overlap(sessions, *((stop, claim) if reverse else (claim, stop)))
            if reverse:
                assert one.status == "cancelled" and other is None
            else:
                assert isinstance(one, Held) and other.status == "cancelled"

    runs = [shared.start(target) for _ in range(LAPS)]
    found = {one.run_id: one for one in shared.host(lambda db: candidates(db, shared.generation, limit=1000))}
    shared.hosted(compete)
    for run_id in runs:
        assert shared.proof(run_id)["fence"] == 2
    assert not {*runs} & {one.run_id for one in shared.host(lambda db: candidates(db, shared.generation, limit=1000))}


def test_a_frozen_transaction_does_not_hold_up_the_next_host(shared: Bench, target: dict[str, Any]) -> None:
    """A suspended process keeps its row locks. The server has to end its transaction."""
    held = shared.take(shared.start(target))
    before = shared.rows(held.run_id)

    async def freeze(sessions: Sessions) -> Any:
        async with sessions() as db:
            await db.begin()
            await give_back(db, shared.generation, held)
            await db.flush()
            started = asyncio.get_running_loop().time()
            # Everything after this point happens while that transaction sleeps.
            state = None
            while state is None:
                try:
                    async with sessions() as other, other.begin():
                        state = await shared.cancelling(other, held.run_id)
                except sa.exc.OperationalError as error:
                    # Its own wait for a lock is limited too, and may end first.
                    assert "lock timeout" in str(error.orig)
            waited = asyncio.get_running_loop().time() - started
            with pytest.raises(sa.exc.DBAPIError):
                await db.commit()
            return state.status, waited

    status, waited = shared.hosted(freeze)
    assert status == "cancelled" and 3 < waited < 9
    assert shared.proof(held.run_id)["events"] == ["run.accepted", "run.queued", "run.started", "run.cancel_requested", "run.cancelled"]
    assert shared.rows(held.run_id) != before


_TABLES = ["t_ai_runs", "t_ai_run_leases", "t_ai_canvas_run_scopes"]
_KINDS = ["message.snapshot", "run.completed"]


@pytest.mark.parametrize(
    ("table", "condition"),
    [*((table, "TRUE") for table in _TABLES), *(("t_ai_run_events", f"NEW.kind = '{kind}'") for kind in _KINDS), ("t_ai_run_outbox", "TRUE"), ("commit", "")],
    ids=lambda value: value.replace("NEW.kind = ", "").strip("'") if isinstance(value, str) else None,
)
def test_an_end_is_whole_or_absent(shared: Bench, target: dict[str, Any], table: str, condition: str, monkeypatch: pytest.MonkeyPatch) -> None:
    held = shared.through(target)
    before = shared.rows(held.run_id)
    if table == "commit":

        async def lost(db: AsyncSession) -> None:
            await finish(db, shared.access, shared.generation, held)
            await db.commit()
            raise ConnectionError("The answer to the commit was lost")

        with pytest.raises(ConnectionError):
            shared.host(lost)
        # The host cannot know. Trying again must not end the Run a second time.
        powerless(shared, held, shared.proof(held.run_id)["step"])
    else:
        with refused(shared.engine, table, condition), pytest.raises(sa.exc.DBAPIError, match="controlled rollback"):
            finished(shared, held)
        assert shared.rows(held.run_id) == before
        shared.expire(held.run_id)
        # Another host reads the saved end again and publishes the same answer.
        held = shared.take(held.run_id, owner="next")
        assert shared.execute(held) == "finished"
        finished(shared, held)
    proof = shared.proof(held.run_id)
    assert proof["status"] == "completed" and proof["answer"] == ANSWER


def test_failures_carry_a_code_and_leave_no_history(shared: Bench, target: dict[str, Any]) -> None:
    held = shared.take(shared.start(target))
    finished(shared, held, "workflow_failed")
    proof = shared.proof(held.run_id)
    assert (proof["status"], proof["code"], proof["answer"]) == ("failed", "workflow_failed", None)
    # A graph that has not reached its end has no answer to publish.
    held = shared.take(shared.start(target))
    with pytest.raises(ProgressUnreadable):
        finished(shared, held)
    shared.host(lambda db: interrupt(db, shared.generation, held, "progress_unreadable"))
    assert (shared.proof(held.run_id)["status"], shared.proof(held.run_id)["code"]) == ("interrupted", "progress_unreadable")


def test_takeovers_without_progress_end_the_run(shared: Bench, target: dict[str, Any]) -> None:
    held = shared.take(shared.start(target))
    for number in range(1, MAX_TAKEOVERS + 1):
        shared.expire(held.run_id)
        held = shared.take(held.run_id)
        assert shared.lease(held.run_id).takeovers == number
        # Giving back is orderly and does not count.
        shared.host(lambda db, held=held: give_back(db, shared.generation, held))
        held = shared.take(held.run_id)
        assert shared.lease(held.run_id).takeovers == number
    # One saved step is enough to start counting again.
    first = shared.take(shared.start(target))
    shared.expire(first.run_id)
    first = shared.take(first.run_id)
    shared.hosted(lambda sessions: PostgresJournal(shared.execution(sessions, first), small()).boundary(1, "{}"))
    assert shared.lease(first.run_id).takeovers == 0
    shared.expire(held.run_id)
    candidate = shared.candidate(held.run_id)
    assert candidate.suspect and not shared.candidate(shared.start(target)).suspect
    assert candidate not in shared.host(lambda db: candidates(db, shared.generation, limit=1000, suspects=False))
    assert shared.host(lambda db: take(db, shared.access, shared.generation, candidate, owner="next")) is None
    proof = shared.proof(held.run_id)
    assert (proof["status"], proof["code"]) == ("interrupted", "no_progress")


@pytest.fixture
def person(shared: Bench) -> Iterator[Bench]:
    with shared.engine.connect() as reader:
        before = reader.execute(sa.select(User.access_token, User.is_active, User.status).where(User.id == shared.owner)).one()
    yield shared
    shared.update(User, User.id == shared.owner, access_token=before[0], is_active=before[1], status=before[2])


def test_signing_out_does_not_stop_an_accepted_run(person: Bench, target: dict[str, Any]) -> None:
    run_id = person.ready(target)
    person.update(User, User.id == person.owner, access_token="INVALID_" + uuid4().hex)
    held = person.take(run_id)
    person.host(lambda db: renew(db, person.access, person.generation, held))
    assert person.execute(held) == "finished"
    finished(person, held)
    assert person.proof(held.run_id)["answer"] == ANSWER
    # Nothing that could sign in again is stored with a Run.
    lease = person.lease(held.run_id)
    assert lease.principal == {"source": "web_session", "user_id": person.owner}


@pytest.mark.parametrize("change", ["disabled", "withdrawn", "republished", "frozen"])
def test_lost_permission_ends_the_run_without_an_answer(person: Bench, target: dict[str, Any], change: str) -> None:
    held, queued = person.through(target), person.start(target)
    code, reason = "RUN_NOT_FOUND", "revoked"
    if change == "disabled":
        person.update(User, User.id == person.owner, is_active=False)
    elif change == "withdrawn":
        person.update(UserCanvasVersion, UserCanvasVersion.id == target["revision"], release=False)
    elif change == "republished":
        code, reason = "TARGET_REVISION_CONFLICT", "source_changed"
        dsl = small()
        dsl["components"][END]["obj"]["params"]["content"] = ["another graph"]
        person.update(UserCanvasVersion, UserCanvasVersion.id == target["revision"], dsl=dsl)
    else:
        code, reason = "TARGET_REVISION_CONFLICT", "source_changed"
        person.update(CanvasScope, CanvasScope.id.in_([person.run(held.run_id).scope_id, person.run(queued).scope_id]), frozen=True)
    for call in (lambda db: renew(db, person.access, person.generation, held), lambda db: finish(db, person.access, person.generation, held)):
        with pytest.raises(Refused, match=code):
            person.host(call)
    for run_id in (held.run_id, queued):
        assert person.host(lambda db, run_id=run_id: withdraw(db, person.access, person.generation, run_id))
        proof = person.proof(run_id)
        assert (proof["status"], proof["reason"], proof["answer"]) == ("cancelled", reason, None)
        assert not person.host(lambda db, run_id=run_id: withdraw(db, person.access, person.generation, run_id))


def test_withdraw_needs_a_reason(shared: Bench, target: dict[str, Any]) -> None:
    held = shared.take(shared.start(target))
    before = shared.rows(held.run_id)
    assert not shared.host(lambda db: withdraw(db, shared.access, shared.generation, held.run_id))
    assert shared.rows(held.run_id) == before


def test_background_access_needs_the_exact_person() -> None:
    for principal in ({}, {"source": "web_session"}, {"source": "sdk_api_token", "user_id": "a"}, {"source": "web_session", "user_id": "a", "token": "b"}):
        with pytest.raises(Refused, match="RUN_NOT_FOUND"):
            background_access(principal)


def test_another_engine_is_neither_claimed_nor_continued(shared: Bench, target: dict[str, Any]) -> None:
    old, waiting = shared.take(shared.start(target)), shared.take(shared.start(shared.canvas(flow())))
    assert shared.execute(waiting) == "waiting_input"
    done = shared.through(target)
    finished(shared, done)
    ids = [old.run_id, waiting.run_id, done.run_id]
    shared.expire(old.run_id)
    candidate = shared.candidate(old.run_id)
    shared.update(RunLease, RunLease.run_id.in_(ids), engine=ENGINE + 1)
    shared.answer(waiting.run_id, FORMS)
    for fresh in (True, False):
        found = shared.host(lambda db, fresh=fresh: candidates(db, shared.generation, limit=1000, fresh=fresh))
        assert not {*ids} & {one.run_id for one in found}
    with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
        shared.host(lambda db: take(db, shared.access, shared.generation, candidate, owner="next"))
    left = shared.host(lambda db: maintenance.stranded(db, shared.generation, engine=ENGINE + 1))
    assert {run_id for run_id, _ in left} == {old.run_id, waiting.run_id}
    for run_id in ids:
        assert not shared.host(lambda db, run_id=run_id: maintenance.retire(db, shared.generation, run_id, engine=ENGINE + 2))
        ended = shared.host(lambda db, run_id=run_id: maintenance.retire(db, shared.generation, run_id, engine=ENGINE + 1))
        assert ended is (run_id != done.run_id)
    assert (shared.proof(old.run_id)["status"], shared.proof(old.run_id)["code"]) == ("interrupted", "engine_retired")
    assert (shared.proof(waiting.run_id)["status"], shared.proof(waiting.run_id)["reason"]) == ("cancelled", "engine_retired")
    # Nobody can retire the engine that is running this.
    mine = shared.take(shared.start(target))
    assert not shared.host(lambda db: maintenance.retire(db, shared.generation, mine.run_id, engine=ENGINE))


def test_a_new_run_waits_for_this_release_or_a_later_one(shared: Bench, target: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    fresh, begun = shared.start(target), shared.take(shared.start(target))
    shared.expire(begun.run_id)
    assert shared.lease(fresh).engine == ENGINE

    def found(*, new: bool = True) -> set[str]:
        return {fresh, begun.run_id} & {one.run_id for one in shared.host(lambda db: candidates(db, shared.generation, limit=1000, fresh=new))}

    assert found() == {fresh, begun.run_id} and found(new=False) == {begun.run_id}

    def become(engine: int) -> None:
        for module in (lease, maintenance):
            monkeypatch.setattr(module, "ENGINE", engine)

    candidate = shared.candidate(fresh)
    become(ENGINE - 1)
    assert found() == set()
    with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
        shared.host(lambda db: take(db, shared.access, shared.generation, candidate, owner="older"))
    # Nothing has been saved for a Run that nobody has started, so the next release can begin it.
    become(ENGINE + 1)
    assert found() == {fresh} and found(new=False) == set()
    left = {run_id for run_id, _ in shared.host(lambda db: maintenance.stranded(db, shared.generation, engine=ENGINE, limit=512))}
    assert begun.run_id in left and fresh not in left
    assert not shared.host(lambda db: maintenance.retire(db, shared.generation, fresh, engine=ENGINE)) and shared.run(fresh).status == "queued"
    held = shared.host(lambda db: take(db, shared.access, shared.generation, candidate, owner="later"))
    assert held is not None and shared.lease(fresh).engine == ENGINE + 1


def test_a_drained_gate_starts_nothing_and_lets_work_end(shared: Bench, target: dict[str, Any]) -> None:
    held, queued = shared.take(shared.ready(target)), shared.start(target)
    candidate = shared.candidate(queued)
    shared.expire(held.run_id)
    shared.update(RunIssuer, mode="drain")
    try:
        found = {one.run_id for one in shared.host(lambda db: candidates(db, shared.generation, limit=1000))}
        assert held.run_id in found and queued not in found
        with pytest.raises(Refused, match="RUN_CONTROL_PLANE_UNAVAILABLE"):
            shared.host(lambda db: take(db, shared.access, shared.generation, candidate, owner="next"))
        held = shared.take(held.run_id)
        assert shared.execute(held) == "finished"
        finished(shared, held)
    finally:
        shared.update(RunIssuer, mode="open")
    assert shared.proof(held.run_id)["status"] == "completed" and shared.proof(queued)["status"] == "queued"


def test_a_host_of_another_generation_decides_nothing(shared: Bench, target: dict[str, Any]) -> None:
    held = shared.take(shared.start(target))
    before = shared.rows(held.run_id)
    for call in (
        lambda db: candidates(db, "restored", limit=1),
        lambda db: renew(db, shared.access, "restored", held),
        lambda db: finish(db, shared.access, "restored", held),
        lambda db: give_back(db, "restored", held),
        lambda db: withdraw(db, shared.access, "restored", held.run_id),
        lambda db: maintenance.retire(db, "restored", held.run_id, engine=ENGINE + 1),
    ):
        with pytest.raises(Refused, match="RUN_CONTROL_PLANE_UNAVAILABLE"):
            shared.host(call)
    assert shared.rows(held.run_id) == before


def test_a_conversation_with_earlier_turns_is_refused(shared: Bench) -> None:
    target = shared.canvas(small())
    draft = {key: value for key, value in target.items() if key != "revision"} | {"mode": "draft"}
    first = shared.take(shared.start(draft))
    finished(shared, first, "workflow_failed")
    # A failed attempt leaves no history, so the same conversation may try again.
    second = shared.through(draft)
    finished(shared, second)
    with pytest.raises(Refused, match="RUN_OPERATION_UNSUPPORTED") as refusal:
        shared.start(draft, revision=1)
    assert refusal.value.status == 422 and refusal.value.details == {"reason": "history_not_supported"}
    with pytest.raises(Refused, match="TARGET_REVISION_CONFLICT"):
        shared.start(draft)


def test_events_are_read_in_order_from_any_place(shared: Bench, target: dict[str, Any]) -> None:
    held = shared.through(target)
    finished(shared, held)

    def read(after: int, limit: int) -> list[Any]:
        return shared.host(lambda db: read_events(db, shared.access, shared.generation, held.run_id, after=after, limit=limit))

    whole = read(0, 200)
    assert [event.seq for event in whole] == [*range(1, 9)] and whole[-2].data["parts"][0]["text"] == ANSWER
    for limit in (1, 2, 5):
        pages: list[Any] = []
        while page := read(pages[-1].seq if pages else 0, limit):
            pages += page
        assert pages == whole
    for after, limit in ((-1, 10), (0, 0), (0, 1001)):
        with pytest.raises(Refused, match="RUN_CONTROL_PLANE_UNAVAILABLE"):
            read(after, limit)
    stranger = background_access({"source": "web_session", "user_id": uuid4().hex})
    with pytest.raises(Refused, match="RUN_NOT_FOUND"):
        shared.host(lambda db: read_events(db, stranger, shared.generation, held.run_id, after=0))


def test_erasure_removes_the_answer_and_the_person(shared: Bench, target: dict[str, Any]) -> None:
    held = shared.through(target)
    finished(shared, held)
    assert PRIVATE in json.dumps(shared.rows(held.run_id), default=str)
    shared.update(RunIssuer, mode="drain")
    try:
        scope = shared.run(held.run_id).scope_id
        shared.host(lambda db: maintenance.erase_closed_scope(db, shared.generation, scope))
    finally:
        shared.update(RunIssuer, mode="open")
    everything = json.dumps(shared.rows(held.run_id), default=str)
    assert PRIVATE not in everything and "synthetic-name" not in everything
    assert shared.lease(held.run_id).principal is None
    # That there was an answer, and when, stays.
    assert {event[4] for event in shared.rows(held.run_id)["t_ai_run_events"]} >= {"message.snapshot", "run.completed"}


def test_the_lease_row_cannot_contradict_itself(shared: Bench, target: dict[str, Any]) -> None:
    held = shared.take(shared.start(target))
    for values in ({"until": None}, {"owner": None}, {"engine": None}, {"takeovers": -1}):
        with pytest.raises(sa.exc.IntegrityError, match="ck_run_lease"):
            shared.update(RunLease, RunLease.run_id == held.run_id, **values)
