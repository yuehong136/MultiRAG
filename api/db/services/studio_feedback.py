"""Coordinate threads and opaque expiring passes. A guest can only see replies on that very pass."""

import hmac
from datetime import UTC, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioReview, StudioReviewNote, StudioReviewPass
from api.db.services import studio_reviews as reviews
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json, replay, required
from api.db.services.studio_team import Access, check_owner, nickname
from api.media.studio_collaboration import IssuePass, Note, Resolve
from api.media.studio_protocol import StudioError


def _valid(p: StudioReviewPass) -> bool:
    return not p.revoked_at and p.expires_at > now()


def pass_view(p: StudioReviewPass) -> Json:
    return {
        "id": p.id,
        "title": p.title,
        "feedback": p.feedback,
        "created_at": p.created_at.astimezone(UTC),
        "expires_at": p.expires_at.astimezone(UTC),
        "revoked": bool(p.revoked_at),
        "active": _valid(p),
    }


async def issue(db: AsyncSession, a: Access, row: StudioReview, key: str, body: IssuePass) -> Json:
    a.require()
    title = body.title.strip()
    if not title or type(body.hours) is not int:
        raise StudioError("invalid_studio_request")
    fingerprint = digest(body.secret)
    q = reviews.passes(row)
    if existing := await db.scalar(q.where(StudioReviewPass.request_id == key)):
        replay(existing, fingerprint)
        if existing.title != title or existing.feedback != body.feedback or existing.expires_at - existing.created_at != timedelta(hours=body.hours):
            raise StudioError("request_conflict", 409)
        if not _valid(existing):
            raise StudioError("pass_expired", 409)
        return pass_view(existing)
    if body.feedback:
        reviews.writable(row)
    if (await db.scalar(select(func.count()).select_from(q.subquery())) or 0) >= 64:
        raise StudioError("pass_limit", 409)
    data = a.fields(key, fingerprint)
    p = StudioReviewPass(**data, review_id=row.id, title=title, feedback=body.feedback, expires_at=data["created_at"] + timedelta(hours=body.hours))
    db.add(p)
    await db.commit()
    return pass_view(p)


async def revoke(db: AsyncSession, a: Access, row: StudioReview, link_id: str) -> Json:
    a.require()
    p = await required(db, reviews.passes(row).where(StudioReviewPass.id == link_id), lock=True)
    if not p.revoked_at:
        p.revoked_at = now()
        await db.commit()
    return pass_view(p)


async def guest(db: AsyncSession, link_id: str, secret: str, *, write: bool = False) -> tuple[Actor, StudioReview, StudioReviewPass]:
    p = await required(db, select(StudioReviewPass).where(StudioReviewPass.id == link_id))
    if not _valid(p) or not hmac.compare_digest(p.fingerprint, digest(secret)):
        raise StudioError("studio_not_found", 404)
    owner = Actor(p.tenant_id, p.owner_id)
    await check_owner(db, owner)
    row = await required(db, owner.rows(StudioReview).where(StudioReview.id == p.review_id, StudioReview.branch_id == p.branch_id, StudioReview.project_id == p.project_id), lock=write)
    if write:
        # Always acquire the review before the pass, matching the order used by revocation.
        p = await required(db, reviews.passes(row).where(StudioReviewPass.id == link_id), lock=True)
        if not _valid(p):
            raise StudioError("studio_not_found", 404)
        if not p.feedback:
            raise StudioError("pass_readonly", 403)
    return owner, row, p


def view(n: StudioReviewNote, *, external: bool = False) -> Json:
    guest = n.actor.startswith("pass:")
    return {
        "id": n.id,
        "start": n.start_frame,
        "end": n.end_frame,
        "body": n.body,
        "marks": n.drawing,
        "thread_id": n.thread_id,
        "blocking": n.blocking,
        "resolved": bool(n.resolved_at),
        "guest": guest,
        "author": n.author if guest or not external else "",
        "created_at": n.created_at.astimezone(UTC),
        "shared": n.pass_id is not None,
    }


async def detail(db: AsyncSession, row: StudioReview, *, scope: Access | None = None, link: StudioReviewPass | None = None, known: int | None = None) -> Json:
    q = reviews.notes(row).order_by(StudioReviewNote.created_at, StudioReviewNote.id)
    public = link is not None
    if link:
        q = q.where(StudioReviewNote.pass_id == link.id)
        info: Json = {**reviews.screen(row), "expires_at": link.expires_at.astimezone(UTC), "feedback": link.feedback, "alias": link.title}
    elif scope:
        info = {**reviews.summary(row), "decisions": reviews.audit(row), "role": scope.role}
        if scope.role == "owner":
            info.update(links=[pass_view(v) for v in await db.scalars(reviews.passes(row).order_by(StudioReviewPass.created_at.desc()))], media_id=row.media_id)
    else:
        raise StudioError("studio_not_found", 404)
    if known != row.serial:
        info["notes"] = [view(n, external=public) for n in await db.scalars(q)]
    return info


async def add(db: AsyncSession, row: StudioReview, key: str, body: Note, *, scope: Access | None = None, link: StudioReviewPass | None = None) -> Json:
    if link:
        actor = "pass:" + link.id
        name = link.title
        if body.blocking or body.to_guest:
            raise StudioError("pass_readonly", 403)
    elif scope:
        actor = scope.uid
        name = await nickname(db, scope.uid)
    else:
        raise StudioError("studio_not_found", 404)
    q = reviews.notes(row)
    fp = digest(body.model_dump())
    existing = await db.scalar(q.where(StudioReviewNote.actor == actor, StudioReviewNote.request_id == key))
    if existing:
        replay(existing, fp)
        return view(existing, external=link is not None)
    reviews.writable(row)
    if body.end > row.manifest["frames"]:
        raise StudioError("invalid_review_interval")
    pass_id = link.id if link else None
    if body.thread_id:
        root = await required(db, q.where(StudioReviewNote.id == body.thread_id, StudioReviewNote.thread_id.is_(None)))
        if link and root.pass_id != link.id:
            raise StudioError("studio_not_found", 404)
        if root.resolved_at or (root.start_frame, root.end_frame) != (body.start, body.end):
            raise StudioError("review_changed", 409)
        if not link and bool(root.pass_id) != body.to_guest:
            raise StudioError("audience_changed", 409)
        pass_id = root.pass_id
    elif body.to_guest:
        raise StudioError("audience_changed", 409)
    if link:
        guest_count = select(func.count()).select_from(q.where(StudioReviewNote.actor == actor).subquery())
        if (await db.scalar(guest_count) or 0) >= 80:
            raise StudioError("note_limit", 409)
    if (await db.scalar(select(func.count()).select_from(q.subquery())) or 0) >= 500:
        raise StudioError("note_limit", 409)
    owner = Actor(row.tenant_id, row.owner_id)
    n = StudioReviewNote(
        **owner.fields(key, fp),
        project_id=row.project_id,
        branch_id=row.branch_id,
        review_id=row.id,
        actor=actor,
        pass_id=pass_id,
        thread_id=body.thread_id,
        start_frame=body.start,
        end_frame=body.end,
        author=name,
        body=body.body,
        drawing=[m.model_dump() for m in body.marks],
        blocking=body.blocking,
    )
    db.add(n)
    reviews.changed(row)
    await db.commit()
    return view(n, external=link is not None)


async def resolve(db: AsyncSession, a: Access, row: StudioReview, note_id: str, body: Resolve) -> Json:
    a.require("approver", "editor")
    reviews.writable(row)
    reviews.check_serial(row, body.serial)
    root = await required(db, reviews.notes(row).where(StudioReviewNote.id == note_id, StudioReviewNote.thread_id.is_(None)), lock=True)
    if bool(root.resolved_at) != body.resolved:
        root.resolved_by = a.uid if body.resolved else None
        root.resolved_at = now() if body.resolved else None
        reviews.changed(row)
        await db.commit()
    return view(root)
