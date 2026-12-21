"""Frozen screenings, release manifests and version deltas. Publication never creates a public link."""

from collections import Counter
from datetime import UTC

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.db.db_models import StudioReview, StudioReviewNote, StudioReviewPass
from api.db.services import studio_jobs
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json, replay, required
from api.db.services.studio_team import Access, nickname
from api.media import studio_storage as storage
from api.media.studio_collaboration import Decision, OpenReview
from api.media.studio_compare import difference
from api.media.studio_protocol import SIZES, Cut, StudioError


def reviews(scope: Access) -> Select[tuple[StudioReview]]:
    return scope.owner.rows(StudioReview).where(StudioReview.project_id == scope.pid, StudioReview.branch_id == scope.bid)


async def find(db: AsyncSession, scope: Access, rid: str, *, lock: bool = False) -> StudioReview:
    return await required(db, reviews(scope).where(StudioReview.id == rid), lock=lock)


def screen(row: StudioReview) -> Json:
    return {
        "title": row.title,
        "kind": row.kind,
        "frames": row.manifest["frames"],
        "width": row.manifest["width"],
        "height": row.manifest["height"],
        "state": row.state,
        "serial": row.serial,
        "updated_at": row.updated_at.astimezone(UTC),
    }


def summary(row: StudioReview) -> Json:
    return {**screen(row), "id": row.id, "revision_id": row.revision_id, "number": row.manifest["number"], "created_at": row.created_at.astimezone(UTC)}


async def list_reviews(db: AsyncSession, a: Access) -> Json:
    rows = list(await db.scalars(reviews(a).order_by(StudioReview.created_at.desc(), StudioReview.id.desc())))
    ids = [r.id for r in rows]
    unresolved = a.owner.rows(StudioReviewNote).where(StudioReviewNote.review_id.in_(ids), StudioReviewNote.thread_id.is_(None), StudioReviewNote.resolved_at.is_(None))
    counts = Counter(await db.scalars(unresolved.with_only_columns(StudioReviewNote.review_id))) if ids else Counter()
    return {"items": [{**summary(row), "open": counts[row.id]} for row in rows]}


async def _media(db: AsyncSession, owner: Actor, pid: str, rid: str, kind: str, mid: str) -> tuple[Json, Json | None]:
    if kind == "review":
        job = await studio_jobs.find(db, owner, pid, mid)
        if job.revision_id != rid or job.kind != "review" or job.state != "complete" or "file" not in job.result:
            raise StudioError("delivery_missing", 404)
        return dict(job.result["file"]), job.result.get("poster")
    item = (await owner.assets(db, pid, {mid}))[mid]
    if item.origin.get("kind") != "board" or item.origin.get("revision_id") != rid or item.files["original"]["mime"] != "image/png":
        raise StudioError("delivery_missing", 404)
    return dict(item.files["original"]), item.files.get("poster")


async def content(db: AsyncSession, owner: Actor, row: StudioReview, header: str | None, head: bool, *, poster: bool = False) -> Response:
    file, thumb = await _media(db, owner, row.project_id, row.revision_id, row.kind, row.media_id)
    if file["sha256"] != row.manifest["sha256"] or file["bytes"] != row.manifest["bytes"]:
        raise StudioError("screen_changed", 409)
    if poster:
        if not thumb or thumb.get("mime") != "image/webp":
            raise StudioError("delivery_missing", 404)
        file = thumb
    await db.commit()
    return await storage.content(storage.bucket(owner.tenant_id, owner.owner_id), file, header, head)


async def open_review(db: AsyncSession, a: Access, key: str, body: OpenReview) -> Json:
    a.require()
    fp = digest(body.model_dump())
    existing = await db.scalar(reviews(a).where(StudioReview.request_id == key))
    if existing:
        replay(existing, fp)
        return summary(existing)
    rev = await a.owner.revision(db, a.pid, body.revision_id)
    if rev.branch_id != a.bid:
        raise StudioError("studio_not_found", 404)
    doc = Cut.model_validate(rev.document)
    file, _ = await _media(db, a.owner, a.pid, rev.id, body.kind, body.media_id)
    exact = await db.scalar(reviews(a).where(StudioReview.revision_id == rev.id, StudioReview.media_id == body.media_id))
    if exact:
        if exact.title != body.title:
            raise StudioError("screen_exists", 409)
        return summary(exact)
    if (await db.scalar(select(func.count()).select_from(reviews(a).subquery())) or 0) >= 200:
        raise StudioError("review_limit", 409)
    board = body.kind == "board"
    width, height = SIZES[doc.board.format if board else doc.format]
    manifest = {"number": rev.number, "width": width, "height": height, "frames": 1 if board else doc.duration(), "sha256": file["sha256"], "bytes": file["bytes"], "document": digest(rev.document)}
    row = StudioReview(**a.fields(key, fp), revision_id=rev.id, media_id=body.media_id, kind=body.kind, title=body.title, state="open", serial=1, updated_at=now(), manifest=manifest, decisions=[])
    db.add(row)
    await db.commit()
    return summary(row)


def notes(row: StudioReview) -> Select[tuple[StudioReviewNote]]:
    return select(StudioReviewNote).where(
        StudioReviewNote.review_id == row.id, StudioReviewNote.owner_id == row.owner_id, StudioReviewNote.tenant_id == row.tenant_id, StudioReviewNote.branch_id == row.branch_id
    )


def passes(row: StudioReview) -> Select[tuple[StudioReviewPass]]:
    return select(StudioReviewPass).where(
        StudioReviewPass.review_id == row.id, StudioReviewPass.owner_id == row.owner_id, StudioReviewPass.tenant_id == row.tenant_id, StudioReviewPass.branch_id == row.branch_id
    )


def check_serial(row: StudioReview, serial: int) -> None:
    if serial != row.serial:
        raise StudioError("review_changed", 409)


def changed(row: StudioReview) -> None:
    row.serial += 1
    row.updated_at = now()


def writable(row: StudioReview) -> None:
    if row.state not in ("open", "changes"):
        raise StudioError("review_frozen", 409)


async def compare(db: AsyncSession, a: Access, row: StudioReview, other: StudioReview) -> Json:
    if row.kind != other.kind or row.id == other.id:
        raise StudioError("invalid_comparison")
    before = await a.owner.revision(db, a.pid, other.revision_id)
    after = await a.owner.revision(db, a.pid, row.revision_id)
    delta = difference(Cut.model_validate(before.document), Cut.model_validate(after.document), row.kind)
    # A lock or title edit can change the document without changing its rendered
    # bytes. Keep file equality separate from the structure and the visual diff.
    delta["same_media"] = all(row.manifest[k] == other.manifest[k] for k in ("bytes", "sha256"))
    return delta


async def _counts(db: AsyncSession, row: StudioReview) -> tuple[int, int]:
    q = notes(row).where(StudioReviewNote.thread_id.is_(None), StudioReviewNote.resolved_at.is_(None))
    values = list(await db.scalars(q.with_only_columns(StudioReviewNote.blocking)))
    return len(values), sum(values)


async def publication(db: AsyncSession, a: Access, row: StudioReview) -> Json:
    a.require()
    if row.state != "approved":
        raise StudioError("review_approval_required", 409)
    if (await a.head(db)).id != row.revision_id:
        raise StudioError("release_outdated", 409)
    earlier = await db.scalar(reviews(a).where(StudioReview.kind == row.kind, StudioReview.state == "published").order_by(StudioReview.updated_at.desc(), StudioReview.id.desc()).limit(1))
    file, _ = await _media(db, a.owner, a.pid, row.revision_id, row.kind, row.media_id)
    if file["sha256"] != row.manifest["sha256"]:
        raise StudioError("screen_changed", 409)
    open_count, blocking = await _counts(db, row)
    if blocking:
        raise StudioError("review_blocked", 409)
    last = earlier.id if earlier else None
    record = {
        "version": "cairvo-release/1",
        "review_id": row.id,
        "revision_id": row.revision_id,
        "title": row.title,
        "kind": row.kind,
        "approved": row.decisions[-1]["at"],
        "prior_id": last,
        "unresolved": open_count,
        **row.manifest,
    }
    return {"manifest": record, "previous": summary(earlier) if earlier else None, "delta": (await compare(db, a, row, earlier)) if earlier else None, "proof": digest([record, row.serial])}


def audit(row: StudioReview) -> list[Json]:
    return [{k: v for k, v in step.items() if k in {"at", "name", "action", "reason", "manifest"}} for step in row.decisions]


async def decide(db: AsyncSession, a: Access, row: StudioReview, key: str, body: Decision) -> Json:
    a.require("approver")
    if body.action == "publish":
        a.require()
    fp = digest([a.uid, body.model_dump()])
    if previous := next((v for v in row.decisions if v["key"] == key), None):
        if fp != previous["fingerprint"]:
            raise StudioError("request_conflict", 409)
        return summary(row)
    check_serial(row, body.serial)
    if len(row.decisions) >= 256 or row.state == "published":
        raise StudioError("review_frozen", 409)
    result: Json = {"key": key, "fingerprint": fp, "at": now().astimezone(UTC).isoformat(), "name": await nickname(db, a.uid), "by": a.uid, "action": body.action, "reason": body.reason.strip()}
    if body.action == "publish":
        publication_plan = await publication(db, a, row)
        if publication_plan["proof"] != body.proof:
            raise StudioError("review_changed", 409)
        result["manifest"] = publication_plan["manifest"]
        row.state = "published"
    elif body.action == "reopen":
        if row.state not in ("approved", "changes"):
            raise StudioError("review_changed", 409)
        row.state = "open"
    else:
        writable(row)
        if body.action == "approve":
            if (await _counts(db, row))[1]:
                raise StudioError("review_blocked", 409)
            row.state = "approved"
        else:
            row.state = "changes"
    row.decisions = [*row.decisions, result]
    changed(row)
    await db.commit()
    return summary(row)
