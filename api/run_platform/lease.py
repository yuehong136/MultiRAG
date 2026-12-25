"""Who may execute a Run, decided by PostgreSQL alone.

A lease is valid until the server clock reaches ``until``, read after the Run
is locked. It never becomes valid again, not even if nobody took over. Every
write shows its ``fence`` and is refused without a valid lease. Locks follow
issuer -> history -> source and grants -> Run -> wait -> progress -> event. A
queue that locked the Run first would deadlock with a cancellation.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agent.journal import ENGINE
from api.db.run_models import Run, RunLease, RunProgress
from api.run_platform.access import Access
from api.run_platform.actions import assess, tally
from api.run_platform.canvas import Source, conflict, existing
from api.run_platform.domain import RunStatus
from api.run_platform.ledger import append, authority, claim, clock, free_history, release, state_conflict

LEASE = timedelta(seconds=30)
# The next takeover after this many without a new step ends the Run instead.
MAX_TAKEOVERS = 3


@dataclass(frozen=True, slots=True)
class Held:
    """Execution of one Run, valid only while the Run keeps this fence and its lease lasts."""

    run_id: str
    fence: int


@dataclass(frozen=True, slots=True)
class Candidate:
    """A Run that looked claimable without any lock. Everything is checked again."""

    run_id: str
    scope_id: str
    status: str
    version: int
    fence: int
    principal: dict[str, str]
    takeovers: int

    @property
    def suspect(self) -> bool:
        """It has outlived two executors without a new step. Perhaps it is what ends them."""
        return self.takeovers > 0


async def held_run(db: AsyncSession, generation: str, held: Held, *, write: bool) -> tuple[Run, RunLease]:
    """Lock the Run and prove that this executor still owns it."""
    await authority(db, generation, lock=True)
    run = await db.get(Run, held.run_id, with_for_update={"read": not write}, populate_existing=True)
    lease = await db.get(RunLease, held.run_id, populate_existing=True)
    if run is None or lease is None or run.status != RunStatus.RUNNING or run.fence != held.fence or run.cancel_at is not None or lease.until is None or await clock(db) >= lease.until:
        raise state_conflict()
    return run, lease


def same_source(run: Run, source: Source) -> None:
    if not source.scope or source.scope.frozen or source.digest != run.graph_digest or source.scope.history_revision != run.history_revision:
        raise conflict()


def unbegun() -> sa.ColumnElement[bool]:
    """Runs that an older release has admitted and nobody has started. No saved step binds them to an engine."""
    return sa.and_(Run.started_at.is_(None), sa.or_(RunLease.engine.is_(None), RunLease.engine < ENGINE))


async def _lease(db: AsyncSession, run: Run) -> RunLease:
    lease = await db.get(RunLease, run.id, populate_existing=True)
    if lease is None or not (lease.engine == ENGINE or (run.started_at is None and (lease.engine is None or lease.engine < ENGINE))):
        raise state_conflict()
    return lease


async def begin(db: AsyncSession, access: Access, generation: str, run_id: str, *, expected_version: int, owner: str, lease: timedelta = LEASE) -> Held:
    """Start a queued Run, or continue it with the answer it was waiting for."""
    run, _, prior = await claim(db, access, generation, run_id, expected_version)
    row = await db.get(RunProgress, run.id, with_for_update=True, populate_existing=True)
    grant = await _lease(db, run)
    now = await clock(db)
    if grant.until is not None:
        raise state_conflict()
    if prior is None:
        if row is not None or run.started_at is not None:
            raise state_conflict()
        db.add(RunProgress(run_id=run.id, tenant_id=run.tenant_id, step=0, graph_digest=run.graph_digest, event_seq=run.last_seq, saved_at=now))
    elif row is None or prior.checkpoint.get("progress") != row.step:
        raise state_conflict()
    run.fence += 1
    grant.engine, grant.owner, grant.until, grant.takeovers = ENGINE, owner, now + lease, 0
    await append(db, run, now, "run.started", target=RunStatus.RUNNING, data={"stage": "graph"})
    return Held(run.id, run.fence)


async def take_over(db: AsyncSession, access: Access, generation: str, run_id: str, *, expected_fence: int, owner: str, lease: timedelta = LEASE) -> Held | None:
    """Continue a Run whose executor gave it back or stopped renewing. No public event.

    None means that earlier takeovers got nowhere, and the Run has been ended.
    """
    await authority(db, generation, lock=True)
    run, source = await existing(db, access, run_id, "interaction", lock=True)
    if run.status != RunStatus.RUNNING or run.fence != expected_fence or run.cancel_at is not None or run.payload is None:
        raise state_conflict()
    grant = await _lease(db, run)
    now = await clock(db)
    if grant.engine is None or (grant.until is not None and now < grant.until):
        raise state_conflict()
    same_source(run, source)
    if grant.until is not None:
        if grant.takeovers >= MAX_TAKEOVERS:
            await end_interrupted(db, run, "no_progress")
            return None
        grant.takeovers += 1
    run.fence += 2
    grant.owner, grant.until = owner, now + lease
    return Held(run.id, run.fence)


async def take(db: AsyncSession, access: Access, generation: str, found: Candidate, *, owner: str, lease: timedelta = LEASE) -> Held | None:
    """Claim one candidate, or None at once while anyone else is deciding about it."""
    await authority(db, generation, lock=True)
    if not await free_history(db, found.scope_id):
        return None
    if found.status == RunStatus.QUEUED:
        return await begin(db, access, generation, found.run_id, expected_version=found.version, owner=owner, lease=lease)
    return await take_over(db, access, generation, found.run_id, expected_fence=found.fence, owner=owner, lease=lease)


async def renew(db: AsyncSession, access: Access, generation: str, held: Held, *, lease: timedelta = LEASE) -> None:
    """Extend a lease that is still valid, for a person who may still run this graph.

    The permission is read without locks. The next claim or the end of the
    Run decides again under the locks.
    """
    _, source = await existing(db, access, held.run_id, "interaction", lock=False)
    # First whether it is still ours. The end of a Run moves its history too.
    run, grant = await held_run(db, generation, held, write=False)
    same_source(run, source)
    grant.until = await clock(db) + lease


async def give_back(db: AsyncSession, generation: str, held: Held) -> None:
    """An orderly stop. The next takeover does not count as a failed one."""
    run, _ = await held_run(db, generation, held, write=True)
    await release(db, run)


async def interrupt(db: AsyncSession, generation: str, held: Held, code: str) -> None:
    """The saved step cannot be continued. It is never replaced by a fresh start."""
    run, _ = await held_run(db, generation, held, write=True)
    await end_interrupted(db, run, code)


async def end_interrupted(db: AsyncSession, run: Run, code: str) -> None:
    """The caller holds the lock of a running Run. An unknown outcome is worth more than any other reason."""
    now = await clock(db)
    if await assess(db, run.id, now) != "nothing":
        code = "outcome_unknown"
    await db.flush()
    await release(db, run)
    run.fence += 1
    sent = await tally(db, run.id)
    await append(db, run, now, "run.interrupted", target=RunStatus.INTERRUPTED, data={"code": code} | ({"actions": sent} if sent else {}))


async def candidates(db: AsyncSession, generation: str, *, limit: int, fresh: bool = True, suspects: bool = True, avoid: Collection[str] = ()) -> list[Candidate]:
    """Queued Runs and Runs without a valid lease, oldest first and without locks.

    ``fresh`` admits Runs that nobody has started yet. A host that only
    finishes what an older release began leaves those to the new release. A
    host that already executes one suspect asks for no other ``suspects``.
    """
    gate = await authority(db, generation, lock=False)
    engine = RunLease.engine == ENGINE
    queued = sa.and_(
        Run.status == RunStatus.QUEUED,
        sa.or_(engine, unbegun()) if fresh else sa.and_(engine, Run.started_at.is_not(None)),
        # The form pilot of H0-05.1 starts Runs without saving a step.
        sa.or_(Run.started_at.is_(None), sa.exists().where(RunProgress.run_id == Run.id)),
    )
    abandoned = sa.and_(Run.status == RunStatus.RUNNING, engine, sa.or_(RunLease.until.is_(None), RunLease.until <= sa.func.clock_timestamp()))
    query = (
        sa.select(Run.id, Run.scope_id, Run.status, Run.version, Run.fence, RunLease.principal, RunLease.takeovers)
        .join(RunLease, RunLease.run_id == Run.id)
        # A drained control plane starts nothing, but lets running work end.
        .where(sa.or_(queued, abandoned) if gate.mode == "open" else abandoned, RunLease.principal.is_not(None))
        .order_by(Run.updated_at, Run.id)
        .limit(limit)
    )
    if not suspects:
        query = query.where(RunLease.takeovers == 0)
    if avoid:
        query = query.where(Run.id.not_in(avoid))
    return [Candidate(*row._tuple()) for row in await db.execute(query)]
