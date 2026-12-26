"""What a settler does besides ending Runs: old waits, a new day, used-up keys and old receipts."""

from __future__ import annotations

import asyncio
import random
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from api.db.run_models import Run, RunCommand, RunInteraction, RunIssuer, RunPermit, RunRequest
from api.db.services.canvas_run_access import background_access
from api.run_platform import maintenance
from api.run_platform import settler as settler_module
from api.run_platform.settler import Clerk, Pace, Settler
from tests.support.run_admission import GENER, Lab, answer_binding, cancel_binding, check
from tests.support.run_admission import lab as lab
from tests.support.run_admission import pair_lab as pair_lab
from tests.support.run_admission_faults import shorten, state
from tests.support.run_admission_probe import attach_clock

pytestmark = pytest.mark.integration


@contextmanager
def settler(lab: Lab, **pace: Any) -> Iterator[None]:
    """One settler with the clock of this lab. Nothing tells it when there is something to do."""
    ready, stop, failures = threading.Event(), [], []

    async def work() -> None:
        engine = create_async_engine(lab.engine.url, hide_parameters=True, connect_args={"application_name": "admission-settler"})
        attach_clock(engine, lab.shift)
        leaving = asyncio.Event()
        stop.append(lambda loop=asyncio.get_running_loop(): loop.call_soon_threadsafe(leaving.set))
        ready.set()
        try:
            await Settler(Clerk(async_sessionmaker(engine, expire_on_commit=False, autoflush=False), GENER, background_access), Pace(**({"busy": 0.05, "idle": 0.05} | pace))).run(leaving)
        finally:
            await engine.dispose()

    def run() -> None:
        try:
            with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None) as runner:
                runner.run(work())
        except BaseException as error:
            failures.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(20)
    try:
        yield
    finally:
        stop[0]()
        thread.join(20)
    assert not thread.is_alive() and failures == []


def until(ready: Callable[[], Any], seconds: float = 10) -> None:
    deadline = time.monotonic() + seconds
    while not ready():
        assert time.monotonic() < deadline, "The settler did nothing"
        time.sleep(0.05)


def day(lab: Lab) -> date:
    with lab.engine.connect() as reader:
        return reader.scalars(sa.select(RunIssuer.open_day)).one()


def test_midnight_passes_without_an_operator(lab: Lab) -> None:
    with Session(lab.engine) as db, db.begin():
        now = db.scalars(sa.select(sa.func.clock_timestamp(type_=sa.DateTime(timezone=True)))).one().astimezone(UTC)
        db.get_one(RunIssuer, 1).open_day = now.date() - timedelta(days=1)
    shift = int((now.replace(hour=0, minute=0, second=0, microsecond=0) - now).total_seconds())
    lab.shift.value = shift - 60
    binding = lab.message()
    try:
        held, unseen = lab.a.reserve(binding), lab.b.ticket()
        with settler(lab):
            time.sleep(0.5)
            assert day(lab) == now.date() - timedelta(days=1)
            lab.shift.value = shift + 5
            until(lambda: day(lab) == now.date())
            # New keys at once, the old one within its ten minutes, and nothing new for yesterday.
            fresh = lab.b.reserve(binding)
            check(lab.b.register(binding, ticket=unseen), 410, "RESERVATION_BATCH_CLOSED")
            check(lab.b.send(held, body=lab.create_body(binding)), 202)
            check(lab.a.send(fresh, body=lab.create_body(binding)), 202)
        with Session(lab.engine) as db:
            assert [db.get_one(RunRequest, row["request_ref"]).batch for row in (held, fresh)] == [now.date() - timedelta(days=1), now.date()]
    finally:
        lab.shift.value = 0
        lab.host(lambda db: maintenance.advance_day(db, GENER))


def test_an_unanswered_form_is_closed_without_an_operator(lab: Lab) -> None:
    run = lab.wait(lab.create(), lifetime=timedelta(seconds=2))
    kept = lab.wait(lab.create())
    again = lab.message("session", run["thread_id"])
    key = lab.a.reserve(again)
    check(lab.a.send(key, body=lab.create_body(again)), 409, "RUN_STATE_CONFLICT")
    with settler(lab):
        until(lambda: lab.proof(run["id"])["status"] == "cancelled")
    proof = lab.proof(run["id"])
    assert proof["reason"] == "expired" and proof["waits"][0][1] == "expired"
    assert lab.proof(kept["id"])["status"] == "waiting_input"
    # Its conversation is free, and the key that was refused before still works.
    check(lab.b.send(key, body=lab.create_body(again)), 202)


def test_answers_and_upkeep_agree_on_every_form(lab: Lab) -> None:
    """An answer arrives around the deadline while two settlers look for old waits all the time."""
    dice, ends, aim = random.Random(20261225), Counter[str](), 0.0
    with settler(lab), settler(lab):
        for _ in range(30):
            lab.canvas()
            run = lab.wait(lab.create(), lifetime=timedelta(seconds=0.8))
            binding, answer = answer_binding(run)
            key, moment = lab.a.reserve(binding), aim + dice.uniform(-0.06, 0.06)
            with lab.engine.connect() as reader:
                reader.execute(
                    sa.select(
                        sa.func.pg_sleep(
                            sa.func.greatest(
                                0, sa.extract("epoch", sa.select(RunInteraction.expires_at).where(RunInteraction.run_id == run["id"]).scalar_subquery() - sa.func.clock_timestamp()) + moment
                            )
                        )
                    )
                )
            reply = lab.b.send(key, body=answer, run_id=run["id"])
            answered = reply.status_code == 202
            if not answered:
                check(reply, 410, "INTERACTION_EXPIRED")
                until(lambda run_id=run["id"]: lab.proof(run_id)["terminal"])  # type: ignore[misc]
            proof = lab.proof(run["id"])
            ends[proof["waits"][0][1]] += 1
            # A slow machine needs longer to deliver an answer, so follow the edge instead of guessing where it is.
            aim += 0.04 if answered else -0.04
            # Either the answer counts and the Run goes on, or it does not and the Run is over. The key follows.
            assert (proof["status"], proof["reason"], proof["waits"][0][1]) == (("queued", None, "submitted") if answered else ("cancelled", "expired", "expired"))
            assert bool(state(lab, key["request_ref"])["accepted_at"]) is answered
    print("answered or expired", dict(ends), "edge", round(aim, 2))
    assert ends["submitted"] >= 5 and ends["expired"] >= 5


def test_a_wait_that_cannot_be_closed_holds_up_nothing(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    # Closed in this order, so the broken one is always first.
    broken, other = (lab.wait(lab.create(), lifetime=timedelta(seconds=seconds))["id"] for seconds in (1, 2))
    close, tried = settler_module.settle_ownerless, 0

    async def failing(db: AsyncSession, generation: str, run_id: str, **options: Any) -> bool:
        nonlocal tried
        if run_id == broken:
            tried += 1
            raise OSError
        return await close(db, generation, run_id, **options)

    with monkeypatch.context() as patch:
        patch.setattr(settler_module, "settle_ownerless", failing)
        with settler(lab):
            until(lambda: lab.proof(other)["status"] == "cancelled")
            until(lambda: tried >= 2)
    assert lab.proof(broken)["status"] == "waiting_input"
    with settler(lab):
        until(lambda: lab.proof(broken)["reason"] == "expired")


def past(lab: Lab, *refs: str) -> datetime:
    """Move these receipts out of every window, into a closed batch."""
    with Session(lab.engine) as db, db.begin():
        now = db.scalars(sa.select(sa.func.clock_timestamp(type_=sa.DateTime(timezone=True)))).one().astimezone(UTC)
        for ref in refs:
            row = db.get_one(RunRequest, ref)
            row.issued_at = now - timedelta(days=8)
            row.batch = row.issued_at.date()
            row.first_until = row.issued_at + timedelta(minutes=10)
            row.replay_until, row.retain_until = row.issued_at + timedelta(days=1), row.issued_at + timedelta(days=7)
            row.accepted_at = row.issued_at + timedelta(seconds=2)
        db.get_one(RunIssuer, 1).retain_until = now
    return now


# Whether anyone still has to find out what this action has done.
STATES = {"unknown": True, "conflict": True, "applied": False, "not_applied": False}


@pytest.mark.parametrize("found", STATES)
def test_the_proof_of_an_unknown_action_is_never_collected(lab: Lab, found: str) -> None:
    binding = lab.message()
    key = lab.a.reserve(binding)
    run_id = check(lab.a.send(key, body=lab.create_body(binding)), 202)["run"]["id"]
    cancel = lab.b.reserve(cancel_binding(run_id))
    check(lab.b.send(cancel, run_id=run_id), 200)
    refs = [key["request_ref"], cancel["request_ref"]]
    now = past(lab, *refs)
    with Session(lab.engine) as db, db.begin():
        run = db.get_one(Run, run_id)
        run.terminal_at = now - timedelta(hours=49)
        command, digests = uuid4().hex, {"args_digest": "0" * 64, "policy_revision": "0" * 64}
        db.add(RunCommand(id=command, tenant_id=run.tenant_id, run_id=run_id, account_ref="bank-1", operation="pay", business_key=command, state=found, created_at=now, settled_at=now, **digests))
        db.flush()
        db.add(RunPermit(id=uuid4().hex, command_id=command, fence=1, issued_at=now, send_before=now + timedelta(seconds=10), **digests))

    def left() -> int:
        with lab.engine.connect() as reader:
            return reader.scalar(sa.select(sa.func.count()).select_from(RunRequest).where(RunRequest.id.in_(refs))) or 0

    with settler(lab, sweep=0.0):
        if not STATES[found]:
            until(lambda: left() == 0)
            return
        time.sleep(1.5)
        assert left() == 2
        # The key is still known, so that it can never start a second Run.
        check(lab.b.send(key, body=lab.create_body(binding)), 410, "REQUEST_KEY_CLOSED")
        with lab.engine.begin() as db:
            db.execute(sa.update(RunCommand).where(RunCommand.id == command).values(state="applied"))
        until(lambda: left() == 0)


def test_upkeep_and_first_uses_agree_on_every_key(lab: Lab) -> None:
    """Both servers, with different current secrets, use keys around their deadline while two settlers sweep all the time."""
    dice = random.Random(20261225)
    accepted = closed = 0
    with settler(lab, sweep=0.0), settler(lab, sweep=0.0), ThreadPoolExecutor(2) as pool:
        for _ in range(30):
            lab.canvas()
            binding = lab.message()
            body, row = lab.create_body(binding), lab.a.reserve(binding)
            shorten(lab, row["request_ref"], 0.4)
            waits = [0.4 + dice.uniform(-0.15, 0.1) for _ in range(2)]

            def use(server: Any, wait: float, row: dict[str, Any] = row, body: dict[str, Any] = body) -> Any:
                time.sleep(wait)
                return server.send(row, body=body)

            replies = list(pool.map(use, (lab.a, lab.b), waits))
            until(lambda row=row: any(state(lab, row["request_ref"])[name] for name in ("accepted_at", "closed_at")))  # type: ignore[misc]
            facts = state(lab, row["request_ref"])
            with lab.engine.connect() as reader:
                runs = list(reader.scalars(sa.select(Run.id).where(Run.target["id"].astext == lab.agent)))
            if facts["accepted_at"]:
                accepted += 1
                assert facts["closed_at"] is None and runs == [facts["run_id"]] and facts["accepted_at"] < facts["first_until"]
                assert {reply.status_code for reply in replies} <= {202, 410} and any(reply.status_code == 202 for reply in replies)
                assert {check(reply, 202)["run"]["id"] for reply in replies if reply.status_code == 202} == {*runs}
            else:
                closed += 1
                assert facts["closed_at"] >= facts["first_until"] and runs == [] and not facts["recoverable"]
                for reply in replies:
                    check(reply, 410, "REQUEST_KEY_CLOSED")
    lab.record("around-the-deadline", accepted=accepted, closed=closed)
    print("accepted", accepted, "closed", closed)
    assert accepted and closed


def test_an_erasure_and_upkeep_do_not_disturb_each_other(lab: Lab) -> None:
    scopes = []
    for _ in range(6):
        run = lab.create()
        check(lab.a.send(lab.a.reserve(cancel_binding(run["id"])), run_id=run["id"]), 200)
        unused = lab.message("session", run["thread_id"])
        shorten(lab, lab.b.reserve(unused)["request_ref"], -0.001)
        scopes.append((run["id"], run["thread_id"]))
    with settler(lab, sweep=0.0):
        try:
            with lab.engine.begin() as db:
                db.execute(sa.update(RunIssuer).values(mode="drain"))
            for _, scope in scopes:
                lab.host(lambda db, scope=scope: maintenance.erase_closed_scope(db, GENER, scope))
        finally:
            with lab.engine.begin() as db:
                db.execute(sa.update(RunIssuer).values(mode="open"))
        with lab.engine.connect() as reader:
            for run_id, scope in scopes:
                assert reader.execute(sa.select(Run.payload, Run.status).where(Run.id == run_id)).one() == (None, "cancelled")
                still = (
                    sa.select(sa.func.count())
                    .select_from(RunRequest)
                    .where(RunRequest.binding["target"]["thread_id"].astext == scope, RunRequest.accepted_at.is_(None), RunRequest.closed_at.is_(None))
                )
                assert reader.scalar(still) == 0
        # The settler has not been stopped by any of this.
        run = lab.wait(lab.create(), lifetime=timedelta(seconds=1))
        until(lambda: lab.proof(run["id"])["reason"] == "expired")
