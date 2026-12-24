"""A pair of takes is two ordinary plan receipts. Only the one the director chose can reach the cut."""

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from agent.sandbox.production.locomotion import direct, install
from api.db.db_models import StudioJob
from api.db.services import studio_jobs as jobs
from api.db.services import studio_performance as performance
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json, replay
from api.media.studio_protocol import Cut, StudioError
from api.media.studio_takes import KEYS, Choice, Takes, settle


async def reserve(db: AsyncSession, owner: Actor, pid: str, key: str, body: Takes) -> tuple[list[Json], bool]:
    """Write both takes in one transaction. Each keeps its own score, lease, approval and retry."""
    owner.require(True)
    await owner.project(db, pid, lock=True)
    fp = digest(["takes", body.model_dump()])
    names = (key, digest(["studio-take/1", key]))
    existing = {r.request_id: r for r in await db.scalars(owner.rows(StudioJob).where(StudioJob.project_id == pid, StudioJob.request_id.in_(names)))}
    if existing:
        for row in existing.values():
            replay(row, fp)
        return [jobs.view(existing[name]) for name in names], False
    await jobs.ensure_available(db, owner, pid, "plan")
    revision = await owner.revision(db, pid, body.revision_id)
    if (await owner.branch(db, pid, revision.branch_id)).head != revision.number:
        raise StudioError("revision_changed", 412)
    target = next((c for c in Cut.model_validate(revision.document).clips if c.id == body.clip_id), None)
    if not target or target.frames != body.source.frames:
        raise StudioError("invalid_plan")
    if target.locked:
        raise StudioError("placement_locked", 409)
    motion, floor, scores = settle(body)
    walking = body.intent == "locomotion"
    if walking and not await asyncio.to_thread(install.runtime, performance.root()):
        raise StudioError("locomotion_unavailable", 503)
    identity = await performance.approve(db, owner, pid, body.source, body.asset, [body.pin])
    source = body.source.model_dump()
    feet = {"origin": body.feet, "digest": digest(floor), "floor": floor}
    rows: list[StudioJob] = []
    for name, letter, acting, score in zip(names, KEYS, body.versions, scores, strict=True):
        fields = owner.fields(name, fp)
        lead = rows[0].id if rows else fields["id"]
        # A sampled take repeats its own seed when it continues, whatever happened to the other one.
        request = {"request": direct.request(fields["id"], body.source.frames, score)} if walking else {}
        payload = {
            "clip_id": body.clip_id,
            "motion": {**motion.model_dump(exclude={"source", "dolly"}), "base": digest(source)},
            "blender": identity,
            "pair": {"id": lead, "key": letter, "label": acting.label.strip(), "feet": feet, "acting": [a.model_dump() for a in acting.accents]},
            "gait": {"score": score.model_dump(), "skill": identity["methods"][0]["name"], "note": acting.note.strip(), "source": source, "usage": {}, **request},
        }
        rows.append(StudioJob(**fields, project_id=pid, revision_id=revision.id, kind="plan", state="queued", due_at=now() + jobs.QUEUE_WINDOW, payload=payload, result={}))
    db.add_all(rows)
    await db.commit()
    return [jobs.view(row) for row in rows], True


async def choose(db: AsyncSession, owner: Actor, pid: str, group: str, body: Choice) -> list[Json]:
    """Keep one finished take. A second page that still shows an older choice is told so instead of overwriting it."""
    owner.require(True)
    await owner.project(db, pid, lock=True)
    lead = await jobs.find(db, owner, pid, group, lock=True)
    pair = list(await db.scalars(owner.rows(StudioJob).where(StudioJob.project_id == pid, StudioJob.payload["pair"]["id"].as_string() == group).order_by(StudioJob.payload["pair"]["key"].as_string())))
    job = next((row for row in pair if row.id == body.job_id), None)
    if job is None:
        raise StudioError("studio_not_found", 404)
    current = lead.payload.get("choice")
    if not current or current["job_id"] != job.id:
        if jobs.state(job) != "complete" or job.result.get("directive", {}).get("approval") != body.approval:
            raise StudioError("performance_changed", 409)
        revision = await owner.revision(db, pid, job.revision_id)
        if (await owner.branch(db, pid, revision.branch_id)).head != revision.number:
            raise StudioError("revision_changed", 412)
        await performance.authority(db, owner, job)
        if (current or {}).get("job_id") != body.previous:
            raise StudioError("choice_changed", 409)
        lead.payload = {**lead.payload, "choice": {"job_id": job.id, "approval": body.approval}}
    await db.commit()
    return [jobs.view(row) for row in pair]


async def adopted(db: AsyncSession, owner: Actor, pid: str, revision_id: str, acted: dict[str, Json]) -> list[Json]:
    """Name the takes these performances came from. A take that was not chosen stops here, whichever page sent it."""
    query = owner.rows(StudioJob).where(StudioJob.project_id == pid, StudioJob.revision_id == revision_id, StudioJob.kind == "plan", StudioJob.payload["pair"]["id"].as_string().is_not(None))
    rows = list(await db.scalars(query.order_by(StudioJob.created_at.desc(), StudioJob.id)))
    chosen = {row.payload["choice"]["job_id"] for row in rows if "choice" in row.payload}
    found: list[Json] = []
    for clip, take in acted.items() if rows else ():
        approval = digest(take)
        same = [r for r in rows if r.state == "complete" and r.payload["clip_id"] == clip and r.result["directive"]["approval"] == approval]
        if not same:
            continue
        row = next((r for r in same if r.id in chosen), None)
        if row is None:
            raise StudioError("take_not_chosen", 409)
        found.append({"clip_id": clip, "job_id": row.id, "group": row.payload["pair"]["id"], "key": row.payload["pair"]["key"], "label": row.payload["pair"]["label"]})
    return found
