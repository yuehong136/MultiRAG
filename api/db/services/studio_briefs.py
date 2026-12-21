"""Scoped editorial handoffs share the project planner's paid slot and lease.

The review notes already exist. Jobs retain their selected IDs, a digest and the
validated suggestions, never another copy of the prompt or guest credentials.
"""

from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioJob, StudioReview, StudioReviewNote, async_db_connection
from api.db.services import studio_dailies, studio_jobs, studio_planner, studio_reviews, studio_team
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json, replay
from api.db.services.studio_team import Access
from api.media import studio_brief as spec
from api.media.model_use import hold_registration
from api.media.studio_protocol import StudioError


def _for(a: Access, row: StudioReview) -> Select[tuple[StudioJob]]:
    return (
        a.owner.rows(StudioJob)
        .where(StudioJob.kind == "plan", StudioJob.project_id == a.pid, StudioJob.revision_id == row.revision_id, StudioJob.payload["review_id"].as_string() == row.id)
        .order_by(StudioJob.created_at.desc(), StudioJob.id.desc())
    )


def receipt(job: StudioJob) -> Json:
    payload = job.payload
    return {
        **studio_jobs.view(job),
        "review_id": payload["review_id"],
        "parent_id": payload.get("parent_id"),
        "language": payload["language"],
        "notes": payload["notes"],
        "serial": payload["serial"],
        "tasks": job.result.get("tasks", []),
    }


async def history(db: AsyncSession, a: Access, rid: str) -> Json:
    a.require()
    row = await studio_reviews.find(db, a, rid)
    return {"items": [receipt(v) for v in await db.scalars(_for(a, row).limit(20))]}


async def save(db: AsyncSession, a: Access, rid: str, key: str, body: spec.Save) -> Json:
    """A local or edited list is a new, private snapshot. It never supersedes a metered receipt."""
    a.require()
    row = await studio_reviews.find(db, a, rid, lock=True)
    fp = digest(["save-brief", rid, body.model_dump()])
    existing = await db.scalar(a.owner.rows(StudioJob).where(StudioJob.project_id == a.pid, StudioJob.request_id == key))
    if existing:
        replay(existing, fp)
        return receipt(existing)
    ids = [item.note_id for item in body.tasks]
    q = studio_reviews.notes(row).where(StudioReviewNote.thread_id.is_(None), StudioReviewNote.id.in_(ids)).with_only_columns(StudioReviewNote.id)
    if set(await db.scalars(q)) != set(ids):
        raise StudioError("review_changed", 409)
    if body.parent_id:
        previous = await db.scalar(_for(a, row).where(StudioJob.id == body.parent_id, StudioJob.state == "complete"))
        if not previous or previous.payload["notes"] != ids:
            raise StudioError("brief_changed", 409)
    payload = {"review_id": rid, "branch_id": a.bid, "notes": ids, "serial": row.serial, "language": body.language, "parent_id": body.parent_id}
    result = {"tasks": [t.model_dump() for t in body.tasks]}
    job = StudioJob(**a.owner.fields(key, fp), project_id=a.pid, revision_id=row.revision_id, kind="plan", state="complete", payload=payload, result=result)
    db.add(job)
    await db.commit()
    return receipt(job)


async def _inputs(db: AsyncSession, a: Access, row: StudioReview, specification: spec.Selection) -> tuple[Json, studio_dailies.Route]:
    a.require()
    a.owner.require(True)
    studio_reviews.check_serial(row, specification.serial)
    if not studio_dailies.permits(specification.model_id, "script"):
        raise StudioError("model_unavailable", 404)
    query = studio_reviews.notes(row).where(StudioReviewNote.thread_id.is_(None), StudioReviewNote.id.in_(specification.notes))
    content = spec.context(specification, {n.id: n.body for n in await db.scalars(query)})
    config, price = await studio_planner.configure(db, a.owner.tenant_id, specification.model_id)
    return content, studio_dailies.Route(config, price, "script")


def _same(selection: spec.Selection) -> str:
    return digest(sorted(selection.notes))


def _proof(row: StudioReview, s: spec.Selection, route: studio_dailies.Route, content: Json, previous: str | None) -> str:
    return digest(["studio-brief/1", row.id, row.revision_id, s.model_dump(), route.fingerprint, content, previous, spec.INSTRUCTIONS, spec.ListOfItems.model_json_schema(), studio_planner.MAX_OUTPUT])


async def quote(db: AsyncSession, a: Access, rid: str, s: spec.Selection, *, lock: bool = False) -> Json:
    a.require()
    row = await studio_reviews.find(db, a, rid, lock=lock)
    content, route = await _inputs(db, a, row, s)
    old = await db.scalar(_for(a, row).where(StudioJob.payload["group"].as_string() == _same(s)).limit(1))
    previous = old.id if old else None
    amount = route.estimate({"context_bytes": spec.size(content)})
    return {
        "review_id": rid,
        "revision_id": row.revision_id,
        "model": route.name,
        "notes": s.notes,
        "language": s.language,
        "model_id": s.model_id,
        "serial": s.serial,
        "previous": previous,
        "previous_state": studio_jobs.state(old) if old else None,
        "estimate_micros": amount,
        "dispatches": 0,
        "max_output": studio_planner.MAX_OUTPUT,
        "proof": _proof(row, s, route, content, previous),
    }


def _fingerprint(rid: str, body: spec.Dispatch) -> str:
    return digest(["review-brief", rid, body.model_dump()])


async def start(db: AsyncSession, a: Access, rid: str, key: str, body: spec.Dispatch) -> tuple[Json, bool]:
    # Writer has already locked the project and branch. A second browser using
    # a different key has to see the earlier call and explicitly quote it again.
    a.require()
    a.owner.require(True)
    fp = _fingerprint(rid, body)
    existing = await db.scalar(a.owner.rows(StudioJob).where(StudioJob.project_id == a.pid, StudioJob.request_id == key))
    if existing:
        replay(existing, fp)
        if existing.payload.get("branch_id") != a.bid:
            raise StudioError("studio_not_found", 404)
        return receipt(existing), False
    s = body.selection
    await studio_jobs.ensure_available(db, a.owner, a.pid, "plan")
    if not await hold_registration(db, s.model_id):
        raise StudioError("model_unavailable", 404)
    ready = await quote(db, a, rid, s, lock=True)
    if ready["previous"] != body.previous or ready["proof"] != body.proof:
        raise StudioError("brief_changed", 409)
    payload = {"review_id": rid, "branch_id": a.bid, "model": ready["model"], "group": _same(s), "notes": s.notes, "serial": s.serial, "language": s.language}
    job = StudioJob(**a.owner.fields(key, fp), project_id=a.pid, revision_id=ready["revision_id"], kind="plan", state="queued", due_at=now() + studio_jobs.QUEUE_WINDOW, payload=payload, result={})
    db.add(job)
    await db.commit()
    return receipt(job), True


async def execute(owner: Actor, job: StudioJob, body: spec.Dispatch) -> Json:
    rid = job.payload["review_id"]
    s = body.selection
    async with async_db_connection() as db:
        await studio_team.check_owner(db, owner)
        a = await studio_team.access(db, owner, job.project_id, job.payload["branch_id"])
        row = await studio_reviews.find(db, a, rid)
        content, route = await _inputs(db, a, row, s)
        if job.revision_id != row.revision_id or _fingerprint(rid, body) != job.fingerprint or _proof(row, s, route, content, body.previous) != body.proof:
            raise StudioError("brief_changed", 409)
        await db.commit()
    owner.require(True)
    if not studio_team.enabled(owner) or not studio_dailies.permits(s.model_id, "script"):
        raise StudioError("model_unavailable", 404)
    raw, meter = await studio_planner.structured(route.config, content, spec.INSTRUCTIONS, spec.ListOfItems, "studio_review_tasks", studio_planner.MAX_OUTPUT)
    result = await studio_planner.bill(s.model_id, meter, route.price)
    try:
        result["tasks"] = spec.tasks(raw, s.notes)
    except StudioError as err:
        result["error"] = err.code
    return result
