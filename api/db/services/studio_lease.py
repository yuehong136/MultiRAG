"""Receipt fencing. Only the first live lease may cross the external submit boundary."""

import asyncio
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.db import UserTenantRole
from api.db.db_models import StudioShoot, Tenant, TenantModel, User, UserTenant, async_db_connection
from api.db.services import studio_inputs as inputs
from api.db.services import studio_shoots as jobs
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json
from api.media.studio_direction import Direction
from api.media.studio_protocol import StudioError


async def authorized(db: AsyncSession, actor: Actor) -> None:
    actor.require()
    access = (
        select(UserTenant.id)
        .join(User, User.id == UserTenant.user_id)
        .join(Tenant, Tenant.id == UserTenant.tenant_id)
        .where(
            UserTenant.tenant_id == actor.tenant_id,
            UserTenant.user_id == actor.owner_id,
            UserTenant.status == "1",
            UserTenant.role.in_([role.value for role in (UserTenantRole.OWNER, UserTenantRole.ADMIN, UserTenantRole.NORMAL)]),
            User.is_active.is_(True),
            User.status == "1",
            Tenant.status == "1",
        )
    )
    if not await db.scalar(access):
        raise StudioError("no_access", 403)


def _write(job: StudioShoot, i: int, item: Json) -> None:
    items = list(job.receipt["items"])
    items[i] = item
    job.receipt = {**job.receipt, "items": items}
    job.due_at = now() + jobs.LEASE


@dataclass(frozen=True, slots=True)
class Lease:
    actor: Actor
    pid: str
    sid: str
    token: str

    @classmethod
    async def claim(cls, actor: Actor, pid: str, sid: str, *, copy: bool, restart_epoch: int = 0) -> tuple["Lease", StudioShoot] | None:
        async with async_db_connection() as db:
            job = await jobs.find(db, actor, pid, sid, lock=True)
            if jobs.status(job) != "queued" or bool(job.receipt.get("read_only")) != copy:
                return None
            if not copy and job.receipt.get("restart_epoch", 0) != restart_epoch:
                return None
            token = uuid4().hex
            job.lease = token
            job.due_at = now() + jobs.LEASE
            job.state = "running"
            await db.commit()
            return cls(actor, pid, sid, token), job

    async def row(self, db: AsyncSession) -> StudioShoot:
        job = await jobs.find(db, self.actor, self.pid, self.sid, lock=True)
        if jobs.status(job) != "running" or job.lease != self.token:
            raise StudioError("job_interrupted", 409)
        return job

    async def heartbeat(self) -> None:
        while True:
            await asyncio.sleep(15)
            async with async_db_connection() as db:
                job = await self.row(db)
                job.due_at = now() + jobs.LEASE
                await db.commit()

    async def read(self, i: int) -> Json:
        async with async_db_connection() as db:
            job = await self.row(db)
            return dict(job.receipt["items"][i])

    async def update(self, i: int, **fields: Any) -> Json:
        async with async_db_connection() as db:
            job = await self.row(db)
            item = {**job.receipt["items"][i], **fields}
            if fields.get("settled") and not job.receipt["items"][i].get("settled"):
                # A retry of the download must not charge aggregate video usage twice.
                tokens = item.get("tokens")
                if tokens and 0 < tokens < 2**31:
                    await db.execute(update(TenantModel).where(TenantModel.id == job.model_id, TenantModel.used_tokens <= 2**31 - 1 - tokens).values(used_tokens=TenantModel.used_tokens + tokens))
            _write(job, i, item)
            await db.commit()
            return item

    async def authority(self) -> None:
        async with async_db_connection() as db:
            await authorized(db, self.actor)
            await self.row(db)

    async def scene(self, spec: Direction, *, copy: bool = False, dispatch: int | None = None) -> inputs.Scene:
        async with async_db_connection() as db:
            # Project -> receipt -> registration, like reserve/approval. No
            # transaction is held during decoding, inference or network waits.
            await self.actor.project(db, self.pid, lock=True)
            job = await self.row(db)
            await authorized(db, self.actor)
            if copy != bool(job.receipt.get("read_only")):
                raise StudioError("job_interrupted", 409)
            if not copy:
                if job.receipt.get("reservation"):
                    from api.db.services import studio_missions

                    studio_missions.require(self.actor)
                    if dispatch is not None and job.receipt.get("methods"):
                        from api.media.studio_mission import Scope

                        batch = await studio_missions.find(db, self.actor, self.pid, job.receipt["reservation"])
                        await studio_missions.methods(db, self.actor, Scope.model_validate(batch.scope["selection"]), lock=True)
                    if job.receipt.get("sequence"):
                        studio_missions.require_sequence(self.actor)
                    if job.receipt.get("repair_from"):
                        from api.db.services import studio_reframe

                        await studio_reframe.authorize(db, self.actor, job)
                if job.receipt.get("stop"):
                    raise StudioError("stopped", 409)
                if now() >= job.expires_at:
                    raise StudioError("plan_expired", 409)
                if jobs.fingerprint(spec, f'"{job.revision_id}"') != job.fingerprint:
                    raise StudioError("plan_changed", 409)
            result = await inputs.scene(db, self.actor, self.pid, spec, f'"{job.revision_id}"', current=not copy)
            if copy:
                if dispatch is not None or any(result.plan[k] != job.scope[k] for k in ("registration", "materials", "adapter")):
                    raise StudioError("plan_changed", 409)
            elif digest(result.plan) != job.scope["plan_digest"]:
                raise StudioError("plan_changed", 409)
            if dispatch is not None:
                item = job.receipt["items"][dispatch]
                limit = job.receipt["limits"]["max_calls"]
                used = sum(1 for i in job.receipt["items"] if i.get("submitted"))
                if item["state"] != "waiting" or (spec.calls and used >= limit):
                    raise StudioError("already_dispatched", 409)
                _write(job, dispatch, {"state": "sending" if spec.calls else "running", "submitted": bool(spec.calls)})
            await db.commit()
            return result

    async def release(self) -> None:
        async with async_db_connection() as db:
            job = await self.row(db)
            items = [{"state": "stopped"} if i["state"] == "waiting" else i for i in job.receipt["items"]]
            job.receipt = {**job.receipt, "items": items}
            job.state = jobs.closed(items)
            job.lease = None
            job.due_at = now() + timedelta(hours=24) if job.state == "recoverable" else None
            await db.commit()
