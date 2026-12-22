"""Run the approved queue one placement at a time. Existing P2 leases own each provider boundary."""

import asyncio
from contextlib import suppress
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioMission, async_db_connection
from api.db.services import studio_checkpoint, studio_lease, studio_runner, studio_schedule, studio_shoots
from api.db.services import studio_missions as jobs
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json
from api.media.studio_direction import Direction
from api.media.studio_mission import Consent, Control, Draft
from api.media.studio_protocol import StudioError


def _close(row: StudioMission, status: str, error: str | None = None) -> None:
    if row.kind == "plan":
        jobs.write(row, status, error=error)
        return
    steps = [{**s, "state": "skipped"} if s["state"] == "pending" else s for s in row.receipt["steps"]]
    if status == "failed" and any(s["state"] == "complete" for s in steps):
        status = "partial"
    jobs.write(row, status, steps=steps, error=error)


async def _sync(db: AsyncSession, actor: Actor, row: StudioMission, *, recover: bool = False) -> bool:
    """Reconcile child receipts. Only expired local work can resume under the same approval."""
    steps = row.receipt["steps"]
    active = [s["shoot_id"] for s in steps if s["state"] == "active"]
    if not active:
        return True
    children = {item.id: item for item in await jobs.shoots(db, actor, row.project_id, active)}
    if any(studio_shoots.status(child) in studio_shoots.ACTIVE for child in children.values()):
        return False
    row.receipt = {**row.receipt, "steps": [studio_checkpoint.projected(row, s, children[s["shoot_id"]], recover=recover) if s["state"] == "active" else s for s in steps]}
    return True


async def _pending(db: AsyncSession, actor: Actor, row: StudioMission, match: str) -> list[Direction]:
    assert row.parent_id
    plan = await jobs.find(db, actor, row.project_id, row.parent_id)
    ids = {s["target_id"] for s in row.receipt["steps"] if s["state"] == "pending"}
    draft = Draft.model_validate(row.scope["draft"])
    subset = Draft(steps=[s for s in draft.steps if s.target_id in ids])
    return await studio_schedule.compile_steps(db, actor, row.project_id, plan, match, subset, lock=True)


async def _resume(db: AsyncSession, actor: Actor, row: StudioMission, match: str, consent: Consent) -> None:
    jobs.require(actor)
    if row.kind != "batch" or jobs.state(row) != "paused":
        raise StudioError("run_changed", 409)
    await jobs.capacity(db, actor, row.project_id)
    await studio_lease.authorized(db, actor)
    if not await _sync(db, actor, row, recover=jobs.waiting(row)):
        raise StudioError("job_busy", 409)
    remaining = jobs.remainder(row)
    if not remaining or any(s["state"] not in ("pending", "complete") for s in row.receipt["steps"]):
        raise StudioError("mission_replan", 409)
    jobs.authorize(consent, remaining["proof"], remaining["budget"])
    specs = await _pending(db, actor, row, match)
    pending = [s for s in row.receipt["steps"] if s["state"] == "pending"]
    for item, spec in zip(pending, specs, strict=True):
        child = await studio_shoots.find(db, actor, row.project_id, item["shoot_id"], lock=True)
        if item.get("restart_local"):
            await studio_checkpoint.verify(db, actor, row, item, spec, child, match)
        else:
            await studio_schedule.check(db, actor, row.project_id, match, spec, child, consent, reservation=row.id)
    row.lease = None
    jobs.write(row, "queued", error=None, resumed=consent.model_dump())


async def control(db: AsyncSession, actor: Actor, pid: str, mid: str, match: str, key: str, body: Control) -> tuple[Json, bool]:
    await actor.project(db, pid, lock=True)
    row = await jobs.find(db, actor, pid, mid, lock=True)
    fp = digest([match, body.model_dump()])
    commands = row.receipt.get("commands", {})
    if key in commands:
        if commands[key] != fp:
            raise StudioError("request_conflict", 409)
        return jobs.view(row), False
    if row.epoch != body.epoch:
        raise StudioError("run_changed", 409)
    if len(commands) >= 128 and body.action != "stop":
        raise StudioError("run_limit", 409)
    current = jobs.state(row)
    if body.action == "resume":
        assert body.consent
        await _resume(db, actor, row, match, body.consent)
    elif body.action == "pause":
        if row.kind != "batch" or current not in ("queued", "running"):
            raise StudioError("run_changed", 409)
        jobs.write(row, "pausing" if any(s["state"] == "active" for s in row.receipt["steps"]) else "paused")
    else:
        if current not in ("queued", "running", "sending", "paused", "pausing"):
            raise StudioError("run_changed", 409)
        if row.kind == "plan" and current == "sending":
            jobs.write(row, "stopping")
        elif row.kind == "batch" and not await _sync(db, actor, row):
            # Request interruption before any further P2 submission. An already sent request may still settle.
            step = next(s for s in row.receipt["steps"] if s["state"] == "active")
            child = await studio_shoots.find(db, actor, pid, step["shoot_id"], lock=True)
            child.receipt = {**child.receipt, "stop": True}
            jobs.write(row, "stopping")
        else:
            _close(row, "stopped")
    row.epoch += 1
    row.receipt = {**row.receipt, "commands": {**commands, key: fp}}
    await db.commit()
    return jobs.view(row), body.action == "resume"


async def _next(actor: Actor, pid: str, mid: str, token: str, epoch: int) -> tuple[str, Direction, int] | None:
    async with async_db_connection() as db:
        await actor.project(db, pid, lock=True)
        row = await jobs.find(db, actor, pid, mid, lock=True)
        if row.kind != "batch" or jobs.waiting(row):
            return None
        if row.state == "queued" and row.epoch == epoch and not row.lease:
            row.lease = token
        if row.lease != token:
            return None
        if not await _sync(db, actor, row):
            # Do not race an active P2 lease. Expiry is reconciled on the next explicit decision.
            return None
        steps = row.receipt["steps"]
        pending = next((s for s in steps if s["state"] == "pending"), None)
        if row.state == "stopping":
            _close(row, "stopped")
        elif any(s["state"] not in ("pending", "complete") for s in steps):
            _close(row, "uncertain" if any(s["state"] == "uncertain" for s in steps) else "failed", "mission_child")
        elif not pending:
            _close(row, "complete")
        elif row.state == "pausing":
            jobs.write(row, "paused")
        elif row.state in ("queued", "running"):
            await studio_lease.authorized(db, actor)
            match = f'"{row.revision_id}"'
            spec = (await _pending(db, actor, row, match))[0]
            if spec.target_id != pending["target_id"]:
                raise StudioError("plan_changed", 409)
            child = await studio_shoots.find(db, actor, pid, pending["shoot_id"], lock=True)
            consent = Consent.model_validate(row.receipt.get("resumed", row.scope["consent"]))
            body = studio_schedule.approval(spec, child, consent)
            jobs.write(row, "running", steps=[{**s, "state": "active"} if s["shoot_id"] == child.id else s for s in steps])
            if pending.get("restart_local"):
                await studio_checkpoint.resume_local(db, actor, row, pending, spec, child, match)
                await db.commit()
                return child.id, spec, row.epoch
            # P2 commits this checkpoint together with its once-only approval. No open transaction spans model calls.
            key = digest(["mission", mid, child.id])
            _, fresh = await studio_shoots.approve(db, actor, pid, child.id, match, key, body, reservation=mid)
            if not fresh:
                raise StudioError("already_approved", 409)
            return child.id, spec, 0
        await db.commit()
        return None


async def _pulse(actor: Actor, pid: str, mid: str, token: str) -> None:
    while True:
        await asyncio.sleep(20)
        async with async_db_connection() as db:
            row = await jobs.find(db, actor, pid, mid, lock=True)
            if row.lease != token or jobs.waiting(row):
                return
            row.due_at = now() + jobs.WINDOW
            await db.commit()


async def run(actor: Actor, pid: str, mid: str, epoch: int) -> None:
    token = uuid4().hex
    try:
        while item := await _next(actor, pid, mid, token, epoch):
            pulse = asyncio.create_task(_pulse(actor, pid, mid, token))
            try:
                if item[2]:
                    await studio_runner.run(actor, pid, item[0], item[1], restart_epoch=item[2])
                else:
                    await studio_runner.run(actor, pid, item[0], item[1])
            finally:
                pulse.cancel()
                with suppress(asyncio.CancelledError):
                    await pulse
    except Exception as exc:
        error = exc.code if isinstance(exc, StudioError) else "job_interrupted"
        async with async_db_connection() as db:
            row = await jobs.find(db, actor, pid, mid, lock=True)
            if row.lease != token and not (row.state == "queued" and row.epoch == epoch and not row.lease):
                return
            if not await _sync(db, actor, row):
                return
            if error == "job_busy":
                jobs.write(row, "paused", error=error)
            else:
                _close(row, "stopped" if row.state == "stopping" else "failed", error)
            await db.commit()
