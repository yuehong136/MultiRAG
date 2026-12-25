"""Lifecycle transitions run under the caller's PostgreSQL transaction.

Only the admission port can create a Run. Only the holder of its lease can
move it through the graph and end it. A cancellation may end a Run that is
still executing, but not before ``conclude`` knows what became of its actions,
or its cutoff has passed. Waiting is
a trusted form checkpoint, never an HTTP verb. Version 1 is a host-selected
form position. Version 2 names a saved step. Version 3 names the approvals
that calls of the current step still need, and no command can answer it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.run_models import CanvasScope, Run, RunCommand, RunEvent, RunInteraction, RunIssuer, RunLease, RunOutbox, RunPermit, RunReceipt
from api.db.services.agent_execution_service import snapshot_digest
from api.run_platform.access import Access
from api.run_platform.actions import assess, close_commands, tally
from api.run_platform.canvas import Source, conflict, existing
from api.run_platform.commands import CanvasTarget, Refused, RunSnapshot, RunState, SubmitInteraction, Waiting, invalid, unavailable
from api.run_platform.domain import DesiredRunState, RunLifecycle, RunStatus
from api.run_platform.forms import first_position, validate_answer, validate_position
from api.run_platform.schemas import RunEventEnvelope

MAX_WAIT = timedelta(days=1)
# A process can stop in the middle of a transaction and keep its row locks. The
# server then ends that transaction, so that a takeover or a cancellation can go on.
_LIMITS = sa.text("SELECT set_config('lock_timeout', '5s', true), set_config('idle_in_transaction_session_timeout', '5s', true)")


async def clock(db: AsyncSession) -> datetime:
    now: datetime | None = await db.scalar(sa.select(sa.func.clock_timestamp()))
    if now is None or now.tzinfo is None:
        unavailable()
    return now.astimezone(UTC)


async def bound_locks(db: AsyncSession) -> None:
    """Every writing transaction starts here, through ``authority`` or an exclusive gate."""
    await db.execute(_LIMITS)


async def authority(db: AsyncSession, generation: str, *, lock: bool) -> RunIssuer:
    if lock:
        await bound_locks(db)
    gate = await db.get(RunIssuer, 1, populate_existing=True, with_for_update={"read": True} if lock else None)
    if gate is None or gate.generation != generation or gate.mode not in {"open", "drain"} or await db.scalar(sa.select(sa.func.pg_is_in_recovery())) or (await clock(db)).date() < gate.open_day:
        unavailable()
    return gate


def state_conflict() -> Refused:
    return Refused(409, "RUN_STATE_CONFLICT")


def lifecycle(run: Run) -> RunLifecycle:
    desired = DesiredRunState.CANCELLED if run.cancel_at else DesiredRunState.RUNNING
    return RunLifecycle(RunStatus(run.status), desired, run.version)


def event_envelope(run: Run, event: RunEvent) -> RunEventEnvelope:
    return RunEventEnvelope(v=2, event_id=event.id, run_id=run.id, thread_id=run.scope_id, turn_id=run.turn_id, seq=event.seq, type=event.kind, created_at=event.created_at, data=event.data)


async def read_events(db: AsyncSession, access: Access, generation: str, run_id: str, *, after: int, limit: int = 200) -> list[RunEventEnvelope]:
    """Committed events behind ``after`` without a gap. A notification only says that it is worth asking."""
    if after < 0 or not 0 < limit <= 1000:
        unavailable()
    await authority(db, generation, lock=False)
    run, _ = await existing(db, access, run_id, "read", lock=False)
    query = sa.select(RunEvent).where(RunEvent.run_id == run.id, RunEvent.seq > after).order_by(RunEvent.seq).limit(limit)
    return [event_envelope(run, event) for event in await db.scalars(query)]


@dataclass(frozen=True, slots=True)
class ActionView:
    """One action of a Run as its owner may see it. ``sent`` says that it was allowed to leave."""

    id: str
    operation: str
    state: str
    sent: bool
    reference: str | None


async def read_actions(db: AsyncSession, access: Access, generation: str, run_id: str, *, limit: int = 200) -> list[ActionView]:
    """What a Run has set in motion outside, also after it has ended. The number is the one that its receiver gave."""
    if not 0 < limit <= 1000:
        unavailable()
    await authority(db, generation, lock=False)
    run, _ = await existing(db, access, run_id, "read", lock=False)
    number = sa.select(RunReceipt.reference).where(RunReceipt.command_id == RunCommand.id, RunReceipt.verdict == "applied").order_by(RunReceipt.observed_at).limit(1).scalar_subquery()
    query = (
        sa.select(RunCommand.id, RunCommand.operation, RunCommand.state, RunPermit.id.is_not(None), number)
        .outerjoin(RunPermit, RunPermit.command_id == RunCommand.id)
        .where(RunCommand.run_id == run.id)
        .order_by(RunCommand.created_at, RunCommand.id)
        .limit(limit)
    )
    return [ActionView(*row._tuple()) for row in await db.execute(query)]


async def append(db: AsyncSession, run: Run, now: datetime, kind: str, *, target: RunStatus | None = None, data: dict[str, Any] | None = None) -> None:
    if target is not None:
        step = lifecycle(run).transition(target, expected_version=run.version)
        if step.terminal:
            await close_commands(db, run, now, completed=target == RunStatus.COMPLETED)
            run.terminal_at = now
        run.version, run.status = step.version, step.status.value
        if target == RunStatus.RUNNING and run.started_at is None:
            run.started_at = now
    elif kind == "message.snapshot":
        if run.status != RunStatus.RUNNING:
            unavailable()
    elif run.last_seq != 0 or kind != "run.accepted":
        unavailable()
    run.updated_at = now
    run.last_seq += 1
    event = RunEvent(id=uuid4().hex, tenant_id=run.tenant_id, run_id=run.id, seq=run.last_seq, kind=kind, data=data or {}, created_at=now)
    event_envelope(run, event)
    # Flush in dependency order. There are intentionally no lazy relationships.
    await db.flush()
    db.add(event)
    await db.flush()
    db.add(RunOutbox(event_id=event.id, topic="event", next_at=now))
    if target == RunStatus.QUEUED:
        db.add(RunOutbox(event_id=event.id, topic="ready", next_at=now))


async def release(db: AsyncSession, run: Run) -> None:
    """Nobody executes this Run any more. The caller holds its lock and moves the fence.

    Call it before changing the Run. Its query flushes, and half a transition
    violates a constraint.
    """
    lease = await db.get(RunLease, run.id, populate_existing=True)
    if lease is not None:
        lease.owner = lease.until = None


async def free_history(db: AsyncSession, scope_id: str | None) -> bool:
    """Lock the history, or return at once while anyone else is deciding about it."""
    query = sa.select(CanvasScope.id).where(CanvasScope.id == scope_id).with_for_update(key_share=True, skip_locked=True)
    return await db.scalar(query) is not None


async def locked_run(db: AsyncSession, run_id: str) -> Run | None:
    """The history first, as every other decision about this Run does."""
    scope_id = await db.scalar(sa.select(Run.scope_id).where(Run.id == run_id))
    if not scope_id:
        return None
    await db.get(CanvasScope, scope_id, with_for_update={"key_share": True}, populate_existing=True)
    return await db.get(Run, run_id, with_for_update=True, populate_existing=True)


def asks_approval(wait: RunInteraction) -> bool:
    return bool(wait.checkpoint.get("v") == 3)


async def last_wait(db: AsyncSession, run: Run, *, lock: bool, forms: bool = False) -> RunInteraction | None:
    """The latest wait. With ``forms`` the latest one that a form answers, because an approval can follow in the same step."""
    stmt = (
        sa.select(RunInteraction)
        .where(RunInteraction.run_id == run.id, RunInteraction.tenant_id == run.tenant_id)
        .order_by(RunInteraction.occurrence.desc(), RunInteraction.revision.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    if forms:
        stmt = stmt.where(RunInteraction.checkpoint["v"].as_integer() != 3)
    return await db.scalar(stmt.with_for_update() if lock else stmt)


def checked_position(wait: RunInteraction, run: Run) -> dict[str, Any]:
    check = wait.checkpoint
    if (
        check.get("v") not in (1, 2, 3)
        or check.get("graph") != run.graph_digest
        or check.get("id") != wait.id
        or check.get("revision") != wait.revision
        or check.get("run_id") != run.id
        or check.get("occurrence") != wait.occurrence
        or snapshot_digest(check) != wait.checkpoint_digest
    ):
        unavailable()
    return check


async def snapshot(db: AsyncSession, run: Run) -> RunSnapshot:
    step = lifecycle(run)
    pending = None
    if step.status == RunStatus.WAITING_INPUT:
        wait = await last_wait(db, run, lock=False)
        if not wait or wait.state != "open":
            unavailable()
        check = checked_position(wait, run)
        pending = Waiting(interaction_id=wait.id, revision=wait.revision, expires_at=wait.expires_at, forms=check["forms"], approvals=check.get("approvals"))
    return RunSnapshot(
        id=run.id,
        status=step.status,
        desired_state=step.desired_state,
        version=run.version,
        last_event_seq=run.last_seq,
        thread_id=run.scope_id,
        turn_id=run.turn_id,
        history_revision=run.history_revision,
        target=CanvasTarget.model_validate(run.target),
        created_at=run.created_at,
        updated_at=run.updated_at,
        started_at=run.started_at,
        terminal_at=run.terminal_at,
        interaction=pending,
        previous_id=run.previous_id,
    )


async def claim(db: AsyncSession, access: Access, generation: str, run_id: str, expected_version: int) -> tuple[Run, Source, RunInteraction | None]:
    """Lock a queued Run for its trusted host. The caller decides what starts."""
    gate = await authority(db, generation, lock=True)
    if gate.mode != "open":
        unavailable()
    run, source = await existing(db, access, run_id, "interaction", lock=True)
    if run.status != RunStatus.QUEUED or run.version != expected_version or run.cancel_at or run.payload is None:
        raise state_conflict()
    if not source.scope or source.scope.frozen or source.digest != run.graph_digest or source.scope.history_revision != run.history_revision:
        raise conflict()
    prior = await last_wait(db, run, lock=True)
    if prior is not None:
        if prior.state != "submitted" or prior.applied_at or prior.response is None:
            raise state_conflict()
        check = checked_position(prior, run)
        if not asks_approval(prior):
            validate_answer(check["forms"], prior.response)
    return run, source, prior


async def add_wait(db: AsyncSession, run: Run, now: datetime, check: dict[str, Any], lifetime: timedelta) -> None:
    """Open one form group or a set of approvals and give up execution. The caller holds the Run lock."""
    wait_id = uuid4().hex
    checkpoint = check | {"id": wait_id, "run_id": run.id, "graph": run.graph_digest, "revision": 1}
    wait = RunInteraction(
        id=wait_id,
        tenant_id=run.tenant_id,
        run_id=run.id,
        occurrence=check["occurrence"],
        revision=1,
        checkpoint=checkpoint,
        checkpoint_digest=snapshot_digest(checkpoint),
        state="open",
        created_at=now,
        expires_at=now + lifetime,
    )
    await release(db, run)
    db.add(wait)
    run.fence += 1
    data = {"interaction_id": wait_id, "revision": 1, "expires_at": wait.expires_at.isoformat(), "forms": check["forms"]}
    if asks_approval(wait):
        data["approvals"] = check["approvals"]
    await append(db, run, now, "interaction.required", target=RunStatus.WAITING_INPUT, data=data)


async def open_wait(
    db: AsyncSession,
    access: Access,
    generation: str,
    run_id: str,
    *,
    expected_version: int,
    previous_submission: str | None = None,
    position: tuple[str, ...] | None = None,
    lifetime: timedelta = timedelta(minutes=30),
) -> RunSnapshot:
    """Commit a host-selected no-send form boundary in the caller transaction.

    Only the first direct Begin -> forms position can be derived here. A later
    host must supply the prior submission and the next stable position together.
    Nothing invokes a component, tool, model or scheduling loop.
    """
    if lifetime <= timedelta() or lifetime > MAX_WAIT:
        unavailable()
    run, source, prior = await claim(db, access, generation, run_id, expected_version)
    occurrence = 1
    if prior is None:
        if previous_submission is not None or position is not None or run.started_at is not None:
            raise state_conflict()
        position = first_position(source.snapshot)
    else:
        # A Run with saved progress continues from its step, never from here.
        if not previous_submission or prior.submission_id != previous_submission or not position or prior.checkpoint["v"] != 1:
            raise state_conflict()
        occurrence = prior.occurrence + 1
    forms = validate_position(source.snapshot, position)
    now = await clock(db)
    run.fence += 1
    await append(db, run, now, "run.started", target=RunStatus.RUNNING, data={"stage": "form_checkpoint"})
    checkpoint = {"v": 1, "path": list(position), "forms": forms, "occurrence": occurrence, "applied_submission": previous_submission}
    if prior is not None and prior.response is not None:
        prior.applied_at = now
        # Store the validated output of this one pure form group, separately
        # from the next group even when both have the same component names.
        checkpoint["answers"] = prior.response
    await add_wait(db, run, now, checkpoint, lifetime)
    return await snapshot(db, run)


async def submit(db: AsyncSession, run: Run, source: Source, command: SubmitInteraction) -> RunInteraction:
    wait = await last_wait(db, run, lock=True)
    if not wait or wait.id != command.interaction_id or wait.revision != command.revision:
        raise Refused(409, "INTERACTION_STATE_CONFLICT")
    now = await clock(db)
    if wait.state == "expired" or (wait.state == "open" and now >= wait.expires_at):
        raise Refused(410, "INTERACTION_EXPIRED")
    if run.status != RunStatus.WAITING_INPUT or wait.state != "open" or asks_approval(wait):
        raise Refused(409, "INTERACTION_STATE_CONFLICT")
    if not source.scope or source.scope.frozen or source.digest != run.graph_digest or source.scope.history_revision != run.history_revision:
        raise conflict()
    check = checked_position(wait, run)
    if check["forms"] != validate_position(source.snapshot, tuple(check["forms"])):
        unavailable()
    try:
        validate_answer(check["forms"], command.response)
    except ValueError:
        invalid()
    wait.state = "submitted"
    wait.submitted_at = now
    wait.submission_id = uuid4().hex
    wait.response = command.response
    await append(db, run, now, "interaction.submitted", target=RunStatus.QUEUED, data={"interaction_id": wait.id, "revision": wait.revision, "form_count": len(command.response)})
    return wait


async def may_have_sent(db: AsyncSession, run_id: str) -> bool:
    return await db.scalar(sa.select(RunPermit.id).join(RunCommand, RunCommand.id == RunPermit.command_id).where(RunCommand.run_id == run_id).limit(1)) is not None


async def conclude(db: AsyncSession, run: Run, now: datetime) -> bool:
    """End a cancelled Run as soon as the evidence allows it, and at its cutoff in any case.

    Only what is committed counts, never what a process remembers. The caller
    holds the lock of the Run. Waiting cannot resolve a contradiction.
    """
    left = await assess(db, run.id, now)
    await db.flush()
    if left == "waiting" and run.cancel_cutoff is not None and now < run.cancel_cutoff:
        return False
    await release(db, run)
    sent = await tally(db, run.id)
    if left == "nothing":
        await append(db, run, now, "run.cancelled", target=RunStatus.CANCELLED, data={"stage": "settled", "actions": sent} if sent else {"stage": "no_dispatch"})
    else:
        await append(db, run, now, "run.interrupted", target=RunStatus.INTERRUPTED, data={"code": "outcome_unknown", "actions": sent})
    return True


async def cancel(db: AsyncSession, run: Run, actor: str, reason: str, observed: int | None) -> tuple[int, RunState]:
    step = lifecycle(run)
    if step.terminal or step.status == RunStatus.CANCEL_REQUESTED:
        return (200 if step.terminal else 202), RunState(id=run.id, status=step.status, version=run.version)
    if observed is not None and observed != run.version:
        raise state_conflict()
    executing = step.status == RunStatus.RUNNING
    if step.status not in {RunStatus.QUEUED, RunStatus.WAITING_INPUT, RunStatus.RUNNING} or run.cancel_at or run.fence % 2 != executing or (run.payload or {}).get("protocol") != "forms-v1":
        unavailable()
    wait = await last_wait(db, run, lock=True)
    if step.status == RunStatus.WAITING_INPUT:
        if not wait or wait.state != "open":
            unavailable()
        wait.state = "expired" if reason == "expired" else "cancelled"
    elif wait and wait.state != "submitted":
        unavailable()
    now = await clock(db)
    await release(db, run)
    run.cancel_at = now
    run.cancel_cutoff = now + timedelta(seconds=30)
    run.cancel_actor = actor
    run.cancel_reason = reason
    # An executor that has not noticed yet loses its writes, and may not send any more.
    run.fence += 1 if executing else 2
    await append(db, run, now, "run.cancel_requested", target=RunStatus.CANCEL_REQUESTED, data={"reason_code": reason})
    # A permit is committed under the lock of its Run, so no new one can appear behind this.
    ended = await conclude(db, run, now)
    return (200 if ended else 202), RunState(id=run.id, status=RunStatus(run.status), version=run.version)
