"""Bounded, host-only operations for Runs.

Each call participates in one explicit transaction. A settler calls some of
them all the time. There are no public cleanup routes, and no fallback writes
during recovery quarantine.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from agent.journal import ENGINE
from api.db.run_models import CanvasScope, Run, RunCommand, RunEvent, RunInteraction, RunIssuer, RunLease, RunNodeResult, RunProgress, RunRequest, RunToolCall, RunTurn
from api.db.services.agent_execution_service import snapshot_digest
from api.run_platform.commands import unavailable
from api.run_platform.domain import TERMINAL_RUN_STATUSES, RunStatus
from api.run_platform.lease import end_interrupted, unbegun
from api.run_platform.ledger import authority, bound_locks, cancel, clock, last_wait, locked_run, state_conflict
from api.run_platform.reservations import RETAIN

Guard = Callable[[AsyncSession, Run], Awaitable[bool]]


async def _exclusive(db: AsyncSession, generation: str) -> RunIssuer:
    await bound_locks(db)
    gate = await db.get(RunIssuer, 1, with_for_update=True, populate_existing=True)
    if not gate:
        unavailable()
    return await authority(db, generation, lock=False)


async def set_gate(db: AsyncSession, generation: str, mode: Literal["open", "drain"], *, replace: str | None = None) -> None:
    """Trust this ledger for a generation, or stop new work in it. An operator decides that, never a server.

    Another generation is only replaced by its name, because its keys, its
    processes and everything that is still open there end with it.
    """
    await bound_locks(db)
    gate = await db.get(RunIssuer, 1, with_for_update=True, populate_existing=True)
    now = await clock(db)
    if gate is None:
        db.add(RunIssuer(id=1, generation=generation, mode=mode, open_day=now.date(), retain_until=now))
        await db.flush()
        return
    if gate.mode == "quarantine":
        raise ValueError("This ledger was put aside after a recovery")
    if gate.generation != generation:
        if replace != gate.generation:
            raise ValueError(f"This ledger belongs to generation {gate.generation}")
        if await db.scalar(sa.select(Run.id).where(Run.terminal_at.is_(None)).limit(1)) is not None:
            raise ValueError("The older generation still has unfinished runs")
        gate.generation = generation
    gate.mode = mode
    if now.date() > gate.open_day:
        gate.open_day = now.date()


async def advance_day(db: AsyncSession, generation: str) -> date:
    """Close the prior UTC batch behind all authorized first insertions."""
    gate = await _exclusive(db, generation)
    today = (await clock(db)).date()
    if today < gate.open_day:
        unavailable()
    gate.open_day = today
    return today


async def day_is_over(db: AsyncSession, generation: str) -> bool:
    """Whether new keys wait for ``advance_day``, which every other command would have to wait for."""
    gate = await authority(db, generation, lock=False)
    return gate.open_day < (await clock(db)).date()


def _bound(limit: int) -> int:
    if not 1 <= limit <= 512:
        raise ValueError("Batch size out of range")
    return limit


async def seal_expired(db: AsyncSession, generation: str, *, limit: int = 100) -> int:
    await authority(db, generation, lock=True)
    stmt = (
        sa.select(RunRequest)
        .where(RunRequest.generation == generation, RunRequest.first_until <= sa.func.clock_timestamp(), RunRequest.accepted_at.is_(None), RunRequest.closed_at.is_(None))
        .order_by(RunRequest.first_until, RunRequest.id)
        .limit(_bound(limit))
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    rows = list(await db.scalars(stmt))
    now = await clock(db)
    for row in rows:
        if row.first_until > now or row.accepted_at or row.closed_at:
            unavailable()
        row.closed_at = now
        row.sealed_key = None
    await db.flush()
    return len(rows)


async def oldest_unsealed(db: AsyncSession, generation: str) -> timedelta:
    await authority(db, generation, lock=False)
    first: datetime | None = await db.scalar(
        sa.select(sa.func.min(RunRequest.first_until)).where(RunRequest.generation == generation, RunRequest.accepted_at.is_(None), RunRequest.closed_at.is_(None))
    )
    return max(timedelta(), (await clock(db)) - first) if first else timedelta()


async def overdue(db: AsyncSession, generation: str, *, limit: int = 100) -> list[tuple[str, int, tuple[str, int]]]:
    """Runs whose form or approval nobody has answered in time, for ``settle_ownerless``. Read without locks."""
    await authority(db, generation, lock=False)
    query = (
        sa.select(Run.id, Run.version, RunInteraction.id, RunInteraction.revision)
        .join(Run, Run.id == RunInteraction.run_id)
        .where(Run.status == RunStatus.WAITING_INPUT, RunInteraction.state == "open", RunInteraction.expires_at <= sa.func.clock_timestamp())
        .order_by(RunInteraction.expires_at, RunInteraction.id)
        .limit(_bound(limit))
    )
    return [(run_id, version, (wait, revision)) for run_id, version, wait, revision in await db.execute(query)]


async def settle_ownerless(
    db: AsyncSession,
    generation: str,
    run_id: str,
    *,
    expected_version: int,
    waiting: tuple[str, int] | None,
    revoked: Guard | None = None,
) -> bool:
    """Close only the observed epoch. Revocation is a fresh locked host decision.

    A stale expiry timer cannot close a submitted or newer wait. No receipt is
    created for the user. A failed authority lookup must raise, not revoke.
    """
    await authority(db, generation, lock=True)
    run = await locked_run(db, run_id)
    if not run or run.version != expected_version or run.status not in {RunStatus.QUEUED, RunStatus.WAITING_INPUT}:
        return False
    wait = await last_wait(db, run, lock=True)
    current = (wait.id, wait.revision) if wait and wait.state == "open" else None
    if current != waiting:
        return False
    if revoked is None:
        if not current or not wait or await clock(db) < wait.expires_at:
            return False
        reason = "expired"
    else:
        if not await revoked(db, run):
            return False
        reason = "revoked"
    await cancel(db, run, "governance:" + reason, reason, expected_version)
    return True


async def stranded(db: AsyncSession, generation: str, *, engine: int | None = None, limit: int = 100) -> list[tuple[str, int | None]]:
    """Unfinished Runs of another engine. This release neither continues nor ends them by itself."""
    await authority(db, generation, lock=False)
    query = sa.select(Run.id, RunLease.engine).join(RunLease, RunLease.run_id == Run.id).where(Run.terminal_at.is_(None), RunLease.engine != ENGINE, ~unbegun())
    if engine is not None:
        query = query.where(RunLease.engine == engine)
    return [(run_id, found) for run_id, found in await db.execute(query.order_by(Run.updated_at, Run.id).limit(_bound(limit)))]


async def retire(db: AsyncSession, generation: str, run_id: str, *, engine: int) -> bool:
    """End a Run after the last host of its engine is gone. Only the operator knows when.

    A process that still executes it loses its fence and can write nothing more.
    """
    await authority(db, generation, lock=True)
    run = await locked_run(db, run_id)
    lease = await db.get(RunLease, run_id, populate_existing=True)
    if engine == ENGINE or run is None or lease is None or lease.engine != engine or run.status in TERMINAL_RUN_STATUSES | {RunStatus.CANCEL_REQUESTED}:
        return False
    if engine < ENGINE and run.started_at is None:
        # This release starts it like any other.
        return False
    if run.status == RunStatus.RUNNING:
        await end_interrupted(db, run, "engine_retired")
    else:
        await cancel(db, run, "governance:engine_retired", "engine_retired", None)
    return run.status in TERMINAL_RUN_STATUSES


async def erase_closed_scope(db: AsyncSession, generation: str, scope_id: str) -> None:
    """Drain-only erasure. Keep the minimal history fence and receipt facts.

    The host separately manages removal of the original v1 resource. Here an
    exclusive gate covers registered aliases, including unconsumed requests.
    """
    gate = await _exclusive(db, generation)
    if gate.mode != "drain":
        unavailable()
    scope = await db.get(CanvasScope, scope_id, with_for_update=True, populate_existing=True)
    if not scope:
        raise state_conflict()
    run_ids = sa.select(Run.id).where(Run.scope_id == scope.id)
    if await db.scalar(sa.select(Run.id).where(Run.scope_id == scope.id, Run.terminal_at.is_(None)).limit(1)):
        raise state_conflict()
    target = RunRequest.binding["target"]
    aliases = [scope.id]
    if "session" in scope.origin:
        aliases.append(scope.origin["session"])
    related = sa.or_(
        RunRequest.run_id.in_(run_ids),
        RunRequest.binding["run_id"].astext.in_(run_ids),
        target["thread_id"].astext.in_(aliases),
        sa.and_(sa.literal(scope.origin["mode"] == "draft"), target["mode"].astext == "draft", target["id"].astext == scope.agent_id),
    )
    requests = list(await db.scalars(sa.select(RunRequest).where(RunRequest.tenant_id == scope.tenant_id, related).with_for_update().execution_options(populate_existing=True)))
    now = await clock(db)
    if any(row.hold or row.generation != generation for row in requests):
        raise state_conflict()
    scope.frozen = True
    for row in requests:
        if not row.closed_at and not row.accepted_at:
            row.closed_at = now
            row.sealed_key = None
    await db.execute(sa.update(Run).where(Run.scope_id == scope.id).values(payload=None))
    await db.execute(sa.update(RunLease).where(RunLease.run_id.in_(run_ids)).values(principal=None))
    # The fact and the order of the answer stay. Its text goes.
    await db.execute(sa.update(RunEvent).where(RunEvent.run_id.in_(run_ids), RunEvent.kind == "message.snapshot").values(data={"redacted": True}))
    for wait in await db.scalars(sa.select(RunInteraction).where(RunInteraction.run_id.in_(run_ids)).with_for_update()):
        wait.response = None
        wait.checkpoint = {"redacted": True}
        wait.checkpoint_digest = snapshot_digest(wait.checkpoint)
    # Which command a call belonged to stays as evidence. What was said goes.
    await db.execute(sa.update(RunToolCall).where(RunToolCall.run_id.in_(run_ids)).values(document=None, digest=None))
    for saved in (RunNodeResult, RunTurn, RunProgress):
        await db.execute(sa.delete(saved).where(saved.run_id.in_(run_ids)))
    await db.flush()


async def collect_receipts(db: AsyncSession, generation: str, *, limit: int = 100) -> int:
    """Delete only expired terminal or sealed proofs from a closed batch.

    No request can ever be created by a business POST. Registration cannot
    re-open a closed batch even after the last receipt has been reclaimed. The
    proof of a Run stays as long as nobody knows what became of its actions.
    """
    gate = await authority(db, generation, lock=True)
    now = await clock(db)
    if now < gate.retain_until:
        return 0
    # Unused cancellation, retry and answer keys still name an original Run
    # even though they have no result FK. A retry can also have a different
    # result. Both references must be old enough before forgetting the proof.
    original = aliased(Run)
    terminal_before = now - timedelta(hours=48)
    stmt = (
        sa.select(RunRequest)
        .outerjoin(Run, Run.id == RunRequest.run_id)
        .outerjoin(original, sa.and_(original.tenant_id == RunRequest.tenant_id, original.id == RunRequest.binding["run_id"].astext))
        .where(
            RunRequest.generation == generation,
            RunRequest.batch < gate.open_day,
            ~RunRequest.hold,
            RunRequest.issued_at <= now - RETAIN,
            RunRequest.retain_until <= now,
            RunRequest.replay_until <= now,
            sa.or_(RunRequest.operation == "message", original.terminal_at <= terminal_before),
            sa.or_(RunRequest.closed_at <= now, sa.and_(RunRequest.accepted_at.is_not(None), Run.terminal_at <= terminal_before)),
            ~sa.exists().where(RunCommand.run_id.in_((Run.id, original.id)), RunCommand.state.in_(("open", "unknown", "conflict"))),
        )
        .order_by(RunRequest.retain_until, RunRequest.id)
        .limit(_bound(limit))
        .with_for_update(of=RunRequest, skip_locked=True)
        .execution_options(populate_existing=True)
    )
    rows = list(await db.scalars(stmt))
    if await clock(db) < now:
        unavailable()
    for row in rows:
        await db.delete(row)
    await db.flush()
    return len(rows)
