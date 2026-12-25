"""Atomic command admission. No caller may publish a Reply before commit."""

from __future__ import annotations

import hmac
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agent.journal import ENGINE
from api.db.run_models import Run, RunInteraction, RunLease, RunRequest
from api.run_platform import ledger
from api.run_platform.access import Access
from api.run_platform.canvas import Source, conflict, existing, server_urls
from api.run_platform.commands import (
    ROOT,
    CancelRun,
    CanvasTarget,
    Command,
    CreateRun,
    Refused,
    Reply,
    RunResult,
    RunState,
    SubmitInteraction,
    command_binding,
    hidden,
    unavailable,
)
from api.run_platform.domain import RunStatus
from api.run_platform.forms import first_position
from api.run_platform.ledger import append, clock, state_conflict
from api.run_platform.preflight import GraphRefused, check_graph, mentioned_servers
from api.run_platform.reservations import (
    Destination,
    authorize_original,
    by_ref,
    check_write,
    closed,
    destination,
    reused,
    writing_allowed,
)
from api.run_platform.tickets import Keyring
from api.run_platform.tools import NO_TOOLS, Tools


async def read(db: AsyncSession, ring: Keyring, access: Access, run_id: str) -> Reply:
    await ledger.authority(db, ring.generation, lock=False)
    run, _ = await existing(db, access, run_id, "read", lock=False)
    return Reply(200, RunResult(run=await ledger.snapshot(db, run)))


async def _accepted(db: AsyncSession, access: Access, row: RunRequest) -> Reply:
    if not row.run_id:
        unavailable()
    if row.operation == "cancel":
        run, _ = await existing(db, access, row.run_id, "cancel", lock=True)
        step = ledger.lifecycle(run)
        if not step.terminal and step.status != RunStatus.CANCEL_REQUESTED:
            unavailable()
        return Reply(200 if step.terminal else 202, RunResult(request_ref=row.id, run=RunState(id=run.id, status=step.status, version=run.version)))
    run, _ = await existing(db, access, row.run_id, "read", lock=True)
    return Reply(202, RunResult(request_ref=row.id, run=await ledger.snapshot(db, run)), f"{ROOT}/{run.id}")


async def _accept(
    db: AsyncSession,
    row: RunRequest,
    run_id: str,
    digest: str,
    wait_until: datetime | None,
) -> None:
    """All rows are locked. Time the CAS itself, not the request or transaction.

    If the clock crossed either deadline while creating the provisional
    event group, the entire caller transaction must roll back.
    """
    await db.flush()
    decision = sa.select(sa.func.clock_timestamp().label("instant")).cte("decision").prefix_with("MATERIALIZED")
    instant = decision.c.instant
    stmt = sa.update(RunRequest).where(
        RunRequest.id == row.id,
        RunRequest.accepted_at.is_(None),
        RunRequest.closed_at.is_(None),
        RunRequest.issued_at <= instant,
        instant < RunRequest.first_until,
    )
    if wait_until is not None:
        stmt = stmt.where(instant < wait_until)
    result = await db.scalar(stmt.values(accepted_at=instant, request_digest=digest, run_id=run_id, sealed_key=None).returning(RunRequest.id).execution_options(synchronize_session=False))
    if result is None:
        now = await ledger.clock(db)
        if now >= row.first_until:
            raise closed()
        if wait_until is not None and now >= wait_until:
            raise Refused(410, "INTERACTION_EXPIRED")
        unavailable()


@dataclass(frozen=True, slots=True)
class Offer:
    """What a host lets people start. Without ``agents`` every graph and every kind of target is allowed."""

    tools: Tools = NO_TOOLS
    agents: Collection[str] | None = None

    def admits(self, target: CanvasTarget) -> bool:
        return self.agents is None or (target.mode == "published" and target.id in self.agents)


async def check_source(db: AsyncSession, snapshot: dict[str, Any], tools: Tools) -> None:
    """Refuse a graph that this host cannot carry through, with the component that is to blame."""
    try:
        first_position(snapshot)
    except ValueError:
        raise Refused(422, "RUN_OPERATION_UNSUPPORTED", details={"reason": "form_required"}) from None
    try:
        check_graph(snapshot, tools, await server_urls(db, mentioned_servers(snapshot)))
    except GraphRefused as error:
        raise Refused(422, "RUN_OPERATION_UNSUPPORTED", details=error.details) from None
    except ValueError:
        raise Refused(422, "RUN_OPERATION_UNSUPPORTED") from None


async def create(db: AsyncSession, access: Access, source: Source, target: CanvasTarget, history_revision: int, payload: dict[str, Any], offer: Offer, previous: Run | None = None) -> Run:
    if not offer.admits(target):
        raise Refused(422, "RUN_OPERATION_UNSUPPORTED", details={"reason": "not_enabled"})
    await check_source(db, source.snapshot, offer.tools)
    scope = await source.bind_scope(db, access, history_revision)
    if await db.scalar(sa.select(Run.id).where(Run.tenant_id == scope.tenant_id, Run.scope_id == scope.id, Run.terminal_at.is_(None))) is not None:
        raise state_conflict()
    if history_revision or source.spoken:
        # A Run starts from the frozen graph alone and would silently forget them.
        raise Refused(422, "RUN_OPERATION_UNSUPPORTED", details={"reason": "history_not_supported"})
    now = await clock(db)
    run = Run(
        id=uuid4().hex,
        tenant_id=scope.tenant_id,
        scope_id=scope.id,
        turn_id=uuid4().hex,
        actor_ref=access.actor_ref,
        history_revision=history_revision,
        previous_id=previous.id if previous else None,
        target=target.model_dump(exclude_none=True),
        graph_digest=source.digest,
        payload=payload,
        status=RunStatus.ACCEPTED.value,
        version=1,
        last_seq=0,
        fence=0,
        created_at=now,
        updated_at=now,
    )
    db.add(run)
    await append(db, run, now, "run.accepted", data={"operation": "retry" if previous else "message", "target_type": target.type, "mode": target.mode})
    await append(db, run, now, "run.queued", target=RunStatus.QUEUED)
    # From the beginning, because a worker of an older release would take a Run without an
    # engine, and end it for a component that it does not know.
    db.add(RunLease(run_id=run.id, tenant_id=run.tenant_id, principal=access.principal, engine=ENGINE, takeovers=0))
    return run


async def _retry(db: AsyncSession, access: Access, dest: Destination, previous: Run, offer: Offer) -> Run:
    wait = await ledger.last_wait(db, previous, lock=True)
    if (
        previous.status != RunStatus.CANCELLED
        or previous.cancel_reason not in {"user_requested", "superseded"}
        or previous.payload is None
        or previous.payload.get("protocol") != "forms-v1"
        or previous.fence % 2
        or (wait and (wait.occurrence != 1 or wait.submission_id is not None))
        # Whatever a graph may look like one day, an action that may have left is never repeated by a click.
        or await ledger.may_have_sent(db, previous.id)
    ):
        raise ledger.state_conflict()
    if previous.graph_digest != dest.source.digest:
        raise conflict()
    return await create(db, access, dest.source, CanvasTarget.model_validate(previous.target), previous.history_revision, previous.payload, offer, previous)


async def _credential(db: AsyncSession, ring: Keyring, access: Access, key: str, *, lock: bool) -> RunRequest:
    row = await by_ref(db, ring, access, ring.reference(key), lock=lock)
    material = ring.material(row.key_version)
    if not hmac.compare_digest(material.digest("request-key", key), row.key_fp):
        hidden()
    return row


async def require_cancel_access(db: AsyncSession, ring: Keyring, access: Access, key: str, run_id: str) -> None:
    """A typed body error must not outrank denial of the key or either target."""
    await ledger.authority(db, ring.generation, lock=False)
    row = await _credential(db, ring, access, key, lock=False)
    await authorize_original(db, access, row, lock=False)
    if row.operation != "cancel" or row.binding["run_id"] != run_id:
        await existing(db, access, run_id, "cancel", lock=False)


async def consume(
    db: AsyncSession,
    ring: Keyring,
    access: Access,
    key: str,
    run_id: str | None,
    command: Command,
    offer: Offer,
) -> Reply:
    """Lock issuer -> request -> canonical history -> source/grants -> Run -> wait."""
    gate = await ledger.authority(db, ring.generation, lock=True)
    row = await _credential(db, ring, access, key, lock=True)
    ref = row.id
    material = ring.material(row.key_version)
    dest = await authorize_original(db, access, row, lock=True, for_command=True)
    binding = command_binding(command, run_id)
    values = binding.model_dump(exclude_none=True)
    if row.binding != values:
        # Only disclose a conflict if the caller can still act on both ends.
        await destination(db, access, binding, lock=False, ref=ref)
    # Both releases read the representation chosen at registration. Never
    # switch digest versions when a comparison fails or a mapping is missing.
    params = command.model_dump(exclude_unset=True)
    if row.canonical_version == 1:
        digest = material.digest("run-command", [1, values, params])
    elif row.canonical_version == 2:
        digest = material.digest("run-command", {"v": 2, "binding": values, "command": params})
    else:
        unavailable()
    check_write(row, await ledger.clock(db))
    if row.binding != values or (row.request_digest is not None and not hmac.compare_digest(row.request_digest, digest)):
        raise reused()
    if row.accepted_at is not None:
        return await _accepted(db, access, row)
    writing_allowed(gate, binding.operation)
    if row.origin_digest != dest.digest:
        raise conflict()
    wait: RunInteraction | None = None
    if isinstance(command, CreateRun):
        run = await create(db, access, dest.source, command.target, command.history_revision, {"protocol": "forms-v1", "input": command.input.model_dump()}, offer)
    else:
        if not dest.run:
            unavailable()
        run = dest.run
        if isinstance(command, CancelRun):
            status, result = await ledger.cancel(db, run, access.actor_ref, command.reason_code, command.observed_run_version)
            await _accept(db, row, run.id, digest, None)
            return Reply(status, RunResult(request_ref=ref, run=result))
        if isinstance(command, SubmitInteraction):
            wait = await ledger.submit(db, run, dest.source, command)
        else:
            run = await _retry(db, access, dest, run, offer)
    await _accept(db, row, run.id, digest, wait.expires_at if wait else None)
    return await _accepted_for_owner(db, access, run, ref)


async def _accepted_for_owner(db: AsyncSession, access: Access, run: Run, ref: str) -> Reply:
    # Admission permission alone is not authorization to read the projection.
    visible, _ = await existing(db, access, run.id, "read", lock=True)
    return Reply(202, RunResult(request_ref=ref, run=await ledger.snapshot(db, visible)), f"{ROOT}/{visible.id}")
