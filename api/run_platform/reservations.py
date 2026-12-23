"""Receipt identity, finite first use, and registration with a UTC batch barrier.

All writes require one caller-owned transaction. A read does not take a row
lock or mint, abandon, close or repair a reservation.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.run_models import Run, RunIssuer, RunRequest
from api.run_platform.access import Access
from api.run_platform.canvas import Source, existing, source_for
from api.run_platform.commands import (
    Binding,
    BindingDocument,
    MessageBinding,
    Operation,
    Receipt,
    Refused,
    Reply,
    Reservation,
    Ticket,
    check_window,
    hidden,
    unavailable,
)
from api.run_platform.ledger import authority, clock
from api.run_platform.tickets import Keyring, Original

FIRST_USE = timedelta(minutes=10)
REPLAY = timedelta(hours=24)
RETAIN = timedelta(days=7)
MAX_OPEN_PER_OPERATION = 64


@dataclass(frozen=True, slots=True)
class Destination:
    source: Source
    run: Run | None

    @property
    def digest(self) -> str:
        return self.run.graph_digest if self.run else self.source.digest


async def destination(db: AsyncSession, access: Access, binding: Binding, *, lock: bool, ref: str, proof_only: bool = False) -> Destination:
    if isinstance(binding, MessageBinding):
        source = await source_for(db, access, binding.target, lock=lock, new_history=ref, proof_only=proof_only)
        return Destination(source, None)
    run, source = await existing(db, access, binding.run_id, binding.operation, lock=lock, proof_only=proof_only)
    return Destination(source, run)


def reused() -> Refused:
    return Refused(409, "IDEMPOTENCY_KEY_REUSED")


def closed() -> Refused:
    return Refused(410, "REQUEST_KEY_CLOSED")


def writing_allowed(gate: RunIssuer, operation: Operation) -> None:
    if gate.mode != "open" and operation != "cancel":
        unavailable()


def check_write(row: RunRequest, now: datetime) -> None:
    if row.closed_at:
        raise closed()
    check_window(row.issued_at, row.first_until, row.replay_until, row.accepted_at is not None, now)


def receipt(row: RunRequest, now: datetime) -> Receipt:
    if now < row.issued_at or (row.accepted_at and now < row.accepted_at) or (row.closed_at and now < row.closed_at):
        unavailable()
    status: str
    if row.accepted_at:
        status = "accepted" if now < row.replay_until else "closed_accepted"
        action = "observe"
    elif row.closed_at:
        status = "closed_unused"
        action = "confirm_new_intent"
    elif now >= row.first_until:
        # A transaction may already have won the conditional update. An
        # expired MVCC image cannot establish that the key was unused.
        unavailable(pending=True)
    else:
        status = "reserved"
        action = "recover_original"
    return Receipt.model_validate(
        {
            "request_ref": row.id,
            "operation": row.operation,
            "status": status,
            "first_use_until": row.first_until,
            "replay_until": row.replay_until,
            "server_time": now,
            "next_action": action,
            "run_id": row.run_id,
        }
    )


async def by_original(db: AsyncSession, ring: Keyring, ticket: Original, *, lock: bool) -> RunRequest | None:
    stmt = sa.select(RunRequest).where(RunRequest.generation == ring.generation, RunRequest.batch == ticket.batch, RunRequest.reservation_id == ticket.nonce).execution_options(populate_existing=True)
    return await db.scalar(stmt.with_for_update() if lock else stmt)


async def by_ref(db: AsyncSession, ring: Keyring, access: Access, ref: str, *, lock: bool) -> RunRequest:
    stmt = sa.select(RunRequest).where(RunRequest.id == ref, RunRequest.actor_ref == access.actor_ref).execution_options(populate_existing=True)
    row = await db.scalar(stmt.with_for_update() if lock else stmt)
    if row is None:
        hidden()
    if row.generation != ring.generation:
        unavailable()
    return row


async def authorize_original(db: AsyncSession, access: Access, row: RunRequest, *, lock: bool, for_command: bool = False) -> Destination:
    if row.actor_ref != access.actor_ref:
        hidden()
    binding = BindingDocument.model_validate(row.binding, strict=True).root
    if row.operation != binding.operation:
        unavailable()
    dest = await destination(db, access, binding, lock=lock, ref=row.id, proof_only=not for_command or row.accepted_at is not None)
    if dest.source.canvas.user_id != row.tenant_id:
        hidden()
    return dest


async def issue_ticket(db: AsyncSession, ring: Keyring, access: Access) -> Reply:
    gate = await authority(db, ring.generation, lock=False)
    if (await clock(db)).date() != gate.open_day:
        unavailable()
    return Reply(200, Ticket(reservation=ring.ticket(access.actor_ref, gate.open_day)))


async def reserve(db: AsyncSession, ring: Keyring, access: Access, token: str, binding: Binding) -> Reply:
    original = ring.original(token, access.actor_ref)
    gate = await authority(db, ring.generation, lock=True)
    # Serialize only first registration per authenticated actor. This also
    # bounds open reservations. Uniqueness and all effects are SQL constraints.
    await db.execute(sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtextextended("run-registration:" + access.actor_ref, 0))))
    row = await by_original(db, ring, original, lock=True)
    values = binding.model_dump(exclude_none=True)
    if row:
        await authorize_original(db, access, row, lock=True)
        if row.binding != values:
            await destination(db, access, binding, lock=False, ref=row.id)
        now = await clock(db)
        check_write(row, now)
        if row.binding != values:
            raise reused()
        summary = receipt(row, now)
        if row.accepted_at:
            return Reply(200, summary)
        key = ring.recover(row.key_version, row.id, row.key_fp, row.sealed_key)
        return Reply(200, Reservation(**summary.model_dump(), request_key=key))

    ref = uuid4().hex
    dest = await destination(db, access, binding, lock=True, ref=ref)
    writing_allowed(gate, binding.operation)
    count = await db.scalar(
        sa.select(sa.func.count())
        .select_from(RunRequest)
        .where(
            RunRequest.actor_ref == access.actor_ref,
            RunRequest.operation == binding.operation,
            RunRequest.closed_at.is_(None),
            RunRequest.accepted_at.is_(None),
            RunRequest.first_until > sa.func.clock_timestamp(),
        )
    )
    # Gate lock is held through commit. Check the batch *after* waiting for
    # all authorization, capacity and identity locks, even on an old retry.
    now = await clock(db)
    if original.batch != now.date() or original.batch != gate.open_day:
        raise Refused(410, "RESERVATION_BATCH_CLOSED")
    if count is None or count >= MAX_OPEN_PER_OPERATION:
        raise Refused(429, "RUN_REQUEST_LIMIT")
    key, fp, sealed = ring.issue(ref)
    row = RunRequest(
        id=ref,
        generation=ring.generation,
        batch=original.batch,
        reservation_id=original.nonce,
        tenant_id=dest.source.canvas.user_id,
        actor_ref=access.actor_ref,
        operation=binding.operation,
        binding=values,
        origin_digest=dest.digest,
        key_version=ring.current,
        key_fp=fp,
        sealed_key=sealed,
        canonical_version=ring.canonical_version,
        issued_at=now,
        first_until=now + FIRST_USE,
        replay_until=now + REPLAY,
        retain_until=now + RETAIN,
    )
    db.add(row)
    await db.flush()
    return Reply(201, Reservation(**receipt(row, now).model_dump(), request_key=key))


async def lookup_ticket(db: AsyncSession, ring: Keyring, access: Access, token: str) -> Reply:
    original = ring.original(token, access.actor_ref)
    await authority(db, ring.generation, lock=False)
    row = await by_original(db, ring, original, lock=False)
    if row is None:
        hidden()
    await authorize_original(db, access, row, lock=False)
    return Reply(200, receipt(row, await clock(db)))


async def lookup_ref(db: AsyncSession, ring: Keyring, access: Access, ref: str, operation: Operation, *, abandon: bool = False) -> Reply:
    await authority(db, ring.generation, lock=abandon)
    row = await by_ref(db, ring, access, ref, lock=abandon)
    if row.operation != operation:
        hidden()
    await authorize_original(db, access, row, lock=abandon)
    now = await clock(db)
    if abandon and not row.accepted_at and not row.closed_at:
        row.closed_at = now
        row.sealed_key = None
        await db.flush()
    return Reply(200, receipt(row, now))
