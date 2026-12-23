"""Twenty repetitions per SQL-confirmed lock order for the admission pilot."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.db.run_models import Run, RunInteraction, RunRequest
from api.run_platform import maintenance
from tests.support.run_admission import GENER, OBSERVED, Lab, Replica, answer_binding, cancel_binding, check, other_finish
from tests.support.run_admission import lab as lab
from tests.support.run_admission import pair_lab as pair_lab
from tests.support.run_admission_faults import barrier, blocked, state

pytestmark = [
    pytest.mark.integration,
    pytest.mark.parametrize("lap", range(20), ids=lambda value: f"round-{value:02}"),
    pytest.mark.parametrize("reverse", [False, True], ids=["first", "reverse"]),
]
Call = tuple[Replica | None, Callable[[], Any]]


def ordered(lab: Lab, point: str, left: Call, right: Call, reverse: bool) -> tuple[Any, Any]:
    (a, f), (b, g) = (right, left) if reverse else (left, right)
    with ThreadPoolExecutor(2) as pool, barrier(lab, point) as locker:
        one = pool.submit(f)
        pid = blocked(lab, a, locker.scalar(sa.select(sa.func.pg_backend_pid())))
        two = pool.submit(g)
        blocked(lab, b, pid)
        locker.rollback()
        x, y = one.result(), two.result()
    return (y, x) if reverse else (x, y)


@pytest.mark.parametrize("change", [False, True], ids=["same", "changed"])
def test_one_original_and_one_command(lab: Lab, lap: int, reverse: bool, change: bool) -> None:
    binding = lab.message()
    ticket = lab.a.ticket()
    other = lab.message("draft") if change else binding
    a, b = ordered(lab, "reservation", (lab.a, lambda: lab.a.register(binding, ticket=ticket)), (lab.b, lambda: lab.b.register(other, ticket=ticket)), reverse)
    accepted = check(b if reverse else a, 201)
    late = a if reverse else b
    if change:
        check(late, 409, "IDEMPOTENCY_KEY_REUSED")
    else:
        original = check(late, 200)
        assert original["request_key"] == accepted["request_key"] and original["request_ref"] == accepted["request_ref"]
    chosen = other if reverse else binding
    first = lab.create_body(chosen)
    second = lab.create_body(chosen, "different") if change else first
    left, right = ordered(lab, "received", (lab.a, lambda: lab.a.send(accepted, body=first)), (lab.b, lambda: lab.b.send(accepted, body=second)), reverse)
    run = check(right if reverse else left, 202)["run"]
    if change:
        check(left if reverse else right, 409, "IDEMPOTENCY_KEY_REUSED")
    else:
        assert check(left if reverse else right, 202)["run"] == run
    assert len(lab.proof(run["id"])["receipts"]) == 1


@pytest.mark.parametrize("case", ["same-key", "changed", "two-actors", "service", "answer", "terminal", "expiry", "revocation"])
def test_cancellation_competitors(lab: Lab, lap: int, reverse: bool, case: str) -> None:
    created = lab.create()
    identifier = created["id"]
    run = created if case == "terminal" else lab.wait(created)
    key = lab.a.reserve(cancel_binding(identifier))
    first = (lab.a, lambda: lab.a.send(key, run_id=identifier))
    peer: dict[str, Any] | None = None
    governance: Callable[[AsyncSession], Any]
    second: Call
    if case in {"same-key", "changed"}:
        reason = "superseded" if case == "changed" else "user_requested"
        second = (lab.b, lambda: lab.b.send(key, run_id=identifier, body={"reason_code": reason}))
    elif case in {"two-actors", "service"}:
        role = "admin" if case == "two-actors" else "service"
        peer = other_key = lab.b.reserve(cancel_binding(identifier), role)
        second = (lab.b, lambda: lab.b.send(other_key, role=role, run_id=identifier))
    elif case == "answer":
        binding, answer = answer_binding(run)
        peer = lab.b.reserve(binding)
        second = (lab.b, lambda: lab.b.send(peer, body=answer, run_id=identifier))
    elif case == "terminal":
        second = (None, lambda: lab.host(lambda db: other_finish(db, identifier)))
    else:
        wait = run["interaction"]["interaction_id"]
        if case == "expiry":
            with lab.engine.begin() as db:
                now = db.execute(sa.select(sa.func.clock_timestamp(type_=sa.DateTime(timezone=True)))).scalar_one()
                db.execute(sa.update(RunInteraction).where(RunInteraction.id == wait).values(created_at=now - timedelta(minutes=31), expires_at=now - timedelta(seconds=1)))
        else:
            with lab.engine.begin() as db:
                db.execute(sa.text("UPDATE test_controls SET active=false WHERE role='service' AND agent=:agent"), {"agent": lab.agent})

        async def revoked(db: AsyncSession, current: Run) -> bool:
            # A synthetic host governance fact, checked while holding the run.
            return bool(
                await db.scalar(
                    sa.text("SELECT NOT active FROM test_controls WHERE role='service' AND tenant_id=:tenant AND agent=:agent FOR SHARE"), {"tenant": current.tenant_id, "agent": lab.agent}
                )
            )

        async def governance(db: AsyncSession) -> bool:
            return await maintenance.settle_ownerless(db, GENER, identifier, expected_version=run["version"], waiting=(wait, 1), revoked=revoked if case == "revocation" else None)

        second = (None, lambda: lab.host(governance))
    a, b = ordered(lab, "event", first, second, reverse)
    facts = lab.proof(identifier)
    if case == "changed":
        check(a if reverse else b, 409, "IDEMPOTENCY_KEY_REUSED")
        check(b if reverse else a, 200)
        assert facts["reason"] == ("superseded" if reverse else "user_requested")
    else:
        check(a, 200)
        if case in {"terminal", "expiry", "revocation"}:
            assert b is reverse
        elif case == "answer":
            if reverse:
                check(b, 202)
                assert facts["waits"][0][1] == "submitted"
            else:
                check(b, 409, "INTERACTION_STATE_CONFLICT")
                assert peer and check(lab.b.lookup(peer, abandon=True), 200)["status"] == "closed_unused"
            assert facts["events"].count("interaction.submitted") == int(reverse)
        else:
            check(b, 200)
    if case == "terminal" and reverse:
        assert facts["status"] == "completed" and not facts["intent"]
    else:
        assert facts["status"] == "cancelled" and facts["cutoff"] - facts["intent"] == timedelta(seconds=30)
        assert facts["events"][-2:] == ["run.cancel_requested", "run.cancelled"]
        if case in {"expiry", "revocation"}:
            assert facts["reason"] == ({"expiry": "expired", "revocation": "revoked"}[case] if reverse else "user_requested")
    owners = [entry[-1] for entry in facts["receipts"] if entry[1] == "cancel"]
    assert len(owners) == len(set(owners)) == 1 + int(case in {"two-actors", "service"})
    assert lab.proof(identifier) == facts


def test_wait_has_one_submission_and_one_application(lab: Lab, lap: int, reverse: bool) -> None:
    current = lab.wait(lab.create())
    identifier = current["id"]
    binding, body = answer_binding(current)
    first = lab.a.reserve(binding)
    other = lab.b.reserve(binding)
    a, b = ordered(lab, "received", (lab.a, lambda: lab.a.send(first, body=body, run_id=identifier)), (lab.b, lambda: lab.b.send(other, body=body, run_id=identifier)), reverse)
    submitted = check(b if reverse else a, 202)["run"]
    check(a if reverse else b, 409, "INTERACTION_STATE_CONFLICT")
    check(lab.a.lookup(first if reverse else other, abandon=True), 200)
    original = lab.proof(identifier)
    assert original["events"].count("interaction.submitted") == 1
    winner = original["waits"][0][2]
    with ThreadPoolExecutor(2) as pool, barrier(lab, "checkpoint") as locker:
        one = pool.submit(lab.wait, submitted, winner)
        pid = blocked(lab, None, locker.scalar(sa.select(sa.func.pg_backend_pid())))
        two = pool.submit(lab.wait, submitted, winner)
        blocked(lab, None, pid)
        locker.rollback()
        assert one.result()["version"] == 7
        from api.run_platform.commands import Refused

        with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
            two.result()
    proof = lab.proof(identifier)
    assert len(proof["waits"]) == 2 and proof["waits"][0][3] and proof["waits"][1][1] == "open"
    assert not lab.host(lambda db: maintenance.settle_ownerless(db, GENER, identifier, expected_version=4, waiting=(binding["interaction_id"], 1)))
    assert lab.proof(identifier) == proof


@pytest.mark.parametrize("closer", ["abandon", "sweep"])
def test_first_use_or_seal(lab: Lab, lap: int, reverse: bool, closer: str) -> None:
    binding = lab.message()
    key = lab.a.reserve(binding)
    ref = key["request_ref"]
    with ThreadPoolExecutor(2) as pool, barrier(lab, "seal" if reverse else "received") as guard:

        def send() -> httpx.Response:
            return lab.a.send(key, body=lab.create_body(binding))

        def seal() -> Any:
            if closer == "sweep":
                return lab.host(lambda db: maintenance.seal_expired(db, GENER))
            return lab.b.lookup(key, abandon=True)

        if reverse and closer == "sweep":
            with lab.engine.begin() as db:
                now = db.execute(sa.select(sa.func.clock_timestamp(type_=sa.DateTime(timezone=True)))).scalar_one()
                db.execute(sa.update(RunRequest).where(RunRequest.id == ref).values(issued_at=now - timedelta(minutes=11), first_until=now - timedelta(minutes=1)))
        first = pool.submit(seal if reverse else send)
        sealing = lab.b if closer == "abandon" else None
        pid = blocked(lab, sealing if reverse else lab.a)
        try:
            # Accelerate the instant seen by both API readers. Only the real
            # clock test in test_run_admission crosses this boundary on wall time.
            lab.shift.value = 660
            for original in (False, True):
                read = lab.b.lookup(key, original=original)
                assert check(read, 503)["error"]["details"] == OBSERVED
            if not reverse and closer == "sweep":
                assert lab.host(lambda db: maintenance.oldest_unsealed(db, GENER)) >= timedelta(seconds=50)
            other = pool.submit(send if reverse else seal)
            if not reverse and closer == "sweep":
                assert other.result() == 0
            else:
                blocked(lab, lab.a if reverse else sealing, pid)
            guard.rollback()
            a, b = first.result(), other.result()
            check(b if reverse else a, 410 if reverse else 202)
            if closer == "abandon":
                assert check(a if reverse else b, 200)["status"] == ("closed_unused" if reverse else "accepted")
            elif reverse:
                assert a == 1
        finally:
            lab.shift.value = 0
    row = state(lab, ref)
    assert bool(row["closed_at"]) == reverse and bool(row["accepted_at"]) != reverse
    with Session(lab.engine) as reader:
        assert reader.get_one(RunRequest, ref).sealed_key is None
