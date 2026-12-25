"""What people may see of Runs. Nothing here writes or decides."""

from __future__ import annotations

from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import UserCanvas, UserCanvasVersion
from api.db.run_models import Run, RunCommand, RunEvent
from api.run_platform.access import Access, Resource
from api.run_platform.admission import Offer, check_source
from api.run_platform.canvas import existing
from api.run_platform.commands import CanvasTarget, Refused, hidden, invalid
from api.run_platform.domain import RunStatus
from api.run_platform.ledger import authority, event_envelope, read_actions
from api.run_platform.views import ActionPage, EventPage, RunEntry, RunPage, TargetView

_EXCERPT = 60


@dataclass(frozen=True, slots=True)
class Holding:
    """Why an Agent has to stay for now. Without it nobody could read these Runs any more."""

    running: int
    unsettled: int

    def __bool__(self) -> bool:
        return bool(self.running or self.unsettled)


async def holding(db: AsyncSession, tenant_id: str, agent_id: str) -> Holding:
    """Runs of anybody that have not ended, and actions with an unknown outcome.

    It is only certain while the caller holds the row of the Agent exclusively,
    because whoever starts a Run shares it.
    """
    ours = (Run.target["id"].astext == agent_id, Run.tenant_id == tenant_id)
    running = await db.scalar(sa.select(sa.func.count()).select_from(Run).where(*ours, Run.terminal_at.is_(None)))
    unsettled = await db.scalar(sa.select(sa.func.count()).select_from(RunCommand).join(Run, Run.id == RunCommand.run_id).where(*ours, RunCommand.state.in_(("unknown", "conflict"))))
    return Holding(running or 0, unsettled or 0)


async def target(db: AsyncSession, access: Access, generation: str, offer: Offer, agent_id: str) -> TargetView:
    """The release that a new Run would use. A person who may not see the Agent learns nothing."""
    gate = await authority(db, generation, lock=False)
    await _seen(db, access, agent_id, starts=True)
    query = sa.select(UserCanvasVersion).where(UserCanvasVersion.user_canvas_id == agent_id, UserCanvasVersion.release.is_(True))
    release = await db.scalar(query.order_by(UserCanvasVersion.create_time.desc(), UserCanvasVersion.id.desc()).limit(1))
    if offer.agents is not None and agent_id not in offer.agents:
        return TargetView(agent_id=agent_id, available=False, reason="not_enabled")
    if release is None or not isinstance(release.dsl, dict):
        return TargetView(agent_id=agent_id, available=False, reason="not_published")
    if gate.mode != "open":
        return TargetView(agent_id=agent_id, available=False, revision=release.id, reason="not_accepting")
    try:
        await check_source(db, release.dsl, offer.tools)
    except Refused as error:
        return TargetView(agent_id=agent_id, available=False, revision=release.id, reason=error.details.get("reason", "graph_not_supported"), component_id=error.details.get("component_id"))
    return TargetView(agent_id=agent_id, available=True, revision=release.id)


async def _seen(db: AsyncSession, access: Access, agent_id: str, *, starts: bool = False) -> str:
    tenant = await db.scalar(sa.select(UserCanvas.user_id).where(UserCanvas.id == agent_id))
    if not tenant or len(tenant) > 32:
        hidden()
    await access.require(db, Resource(tenant, agent_id, "published", access.actor_ref, None), "message" if starts else "read", lock=False)
    return tenant


async def runs(db: AsyncSession, access: Access, generation: str, agent_id: str, *, before: str | None, limit: int) -> RunPage:
    """Only what this person has started. Runs that begin meanwhile never move a later page."""
    await authority(db, generation, lock=False)
    tenant = await _seen(db, access, agent_id)
    mine = sa.select(Run).where(Run.target["id"].astext == agent_id, Run.actor_ref == access.actor_ref, Run.tenant_id == tenant)
    if before is not None:
        last = await db.scalar(mine.where(Run.id == before))
        if last is None:
            invalid()
        mine = mine.where(sa.tuple_(Run.created_at, Run.id) < (last.created_at, last.id))
    found = (await db.scalars(mine.order_by(Run.created_at.desc(), Run.id.desc()).limit(limit + 1))).all()
    return RunPage(runs=[_entry(run) for run in found[:limit]], more=len(found) > limit)


def _entry(run: Run) -> RunEntry:
    text = " ".join(run.payload["input"]["parts"][0]["text"].split()) if run.payload else None
    excerpt = text[: _EXCERPT - 1] + "…" if text and len(text) > _EXCERPT else text
    revision = CanvasTarget.model_validate(run.target).revision
    return RunEntry(id=run.id, status=RunStatus(run.status), revision=revision, excerpt=excerpt, created_at=run.created_at, updated_at=run.updated_at, terminal_at=run.terminal_at)


async def events(db: AsyncSession, access: Access, generation: str, run_id: str, *, after: int, limit: int) -> EventPage:
    await authority(db, generation, lock=False)
    run, _ = await existing(db, access, run_id, "read", lock=False)
    require_cursor(run, after)
    return await following(db, run, after, limit)


def require_cursor(run: Run, after: int) -> None:
    if after > run.last_seq:
        raise Refused(400, "CURSOR_CONFLICT")


async def following(db: AsyncSession, run: Run, after: int, limit: int) -> EventPage:
    """The caller has decided that these may be read, and reads the Run in the same snapshot."""
    query = sa.select(RunEvent).where(RunEvent.run_id == run.id, RunEvent.seq > after).order_by(RunEvent.seq).limit(limit)
    found = [event_envelope(run, event) for event in await db.scalars(query)]
    return EventPage(events=found, cursor=found[-1].seq if found else after, last_event_seq=run.last_seq, terminal=run.terminal_at is not None)


async def actions(db: AsyncSession, access: Access, generation: str, run_id: str) -> ActionPage:
    return ActionPage(actions=await read_actions(db, access, generation, run_id))
