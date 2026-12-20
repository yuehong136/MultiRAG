"""Minimal projections for private lists. Never select a prompt, layer manifest or OCR text here."""

from datetime import datetime
from typing import Any

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import case, func, literal, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import ScalarSelect

from api.db.db_models import ImageArtwork, ImageBatch, ImageFavorite, ImageVersion, ImageVersionRef
from api.db.services.artwork_store import Owner, digest, now
from api.db.services.image_request import ImageGenerationError
from api.media.artwork_protocol import Search
from common import settings


class Page:
    def __init__(self, owner: Owner, scope: Any, cursor: str | None) -> None:
        self.codec = URLSafeTimedSerializer(settings.SECRET_KEY, salt="artwork-v1-" + digest([owner.keys(), scope]))
        self.snapshot = now()
        self.before: tuple[datetime, str] | None = None
        if cursor is not None:
            try:
                stamp, pivot, key = self.codec.loads(cursor, max_age=86400)
                self.snapshot = datetime.fromisoformat(stamp)
                self.before = (datetime.fromisoformat(pivot), key)
            except (BadData, ValueError, TypeError):
                raise ImageGenerationError("invalid_cursor") from None

    def cursor(self, stamp: datetime, key: str) -> str:
        return str(self.codec.dumps([self.snapshot.isoformat(), stamp.isoformat(), key]))


def version_file(owner: Owner, role: str) -> ScalarSelect[Any]:
    return (
        select(ImageVersionRef.file_id)
        .where(owner.scope(ImageVersionRef), ImageVersionRef.version_id == ImageVersion.id, ImageVersionRef.role == role)
        .order_by(ImageVersionRef.ordinal.desc())
        .limit(1)
        .correlate(ImageVersion)
        .scalar_subquery()
    )


def _favorite(owner: Owner) -> Any:
    return select(ImageFavorite.id).where(owner.scope(ImageFavorite), ImageFavorite.version_id == ImageVersion.id).correlate(ImageVersion).exists()


def _cover(owner: Owner, artwork: ImageArtwork | None = None) -> Any:
    eligible = (
        select(
            ImageVersion.id.label("cover_version_id"),
            func.coalesce(version_file(owner, "flat"), version_file(owner, "export")).label("cover_file_id"),
            version_file(owner, "thumbnail").label("thumbnail_file_id"),
        )
        .where(owner.scope(ImageVersion), ImageVersion.artwork_id == ImageArtwork.id, ImageVersion.state == "active", ImageVersion.output["kind"].astext != "files")
        .order_by(case((ImageArtwork.primary_version_id == ImageVersion.id, 0), else_=1), ImageVersion.created_at.desc(), ImageVersion.id.desc())
        .limit(1)
        .correlate(ImageArtwork)
        .lateral()
    )
    count = (
        select(func.count())
        .select_from(ImageVersion)
        .where(owner.scope(ImageVersion), ImageVersion.artwork_id == ImageArtwork.id, ImageVersion.state == "active")
        .correlate(ImageArtwork)
        .scalar_subquery()
    )
    query = (
        select(ImageArtwork.id, ImageArtwork.title, ImageArtwork.revision, ImageArtwork.updated_at, ImageArtwork.primary_version_id, count.label("version_count"), eligible)
        .select_from(ImageArtwork)
        .outerjoin(eligible, literal(True))
        .where(owner.scope(ImageArtwork), ImageArtwork.state == "active")
    )
    return query.where(ImageArtwork.id == artwork.id) if artwork else query


async def search(db: AsyncSession, owner: Owner, body: Search) -> dict[str, Any]:
    page = Page(owner, ["work", body.model_dump(mode="json", exclude={"cursor"})], body.cursor)
    query = _cover(owner)
    if body.text and body.text.strip():
        query = query.where(ImageArtwork.title.icontains(body.text.strip(), autoescape=True))
    if body.source or body.model_id or body.favorite is not None:
        candidate = select(ImageVersion.id).where(owner.scope(ImageVersion), ImageVersion.artwork_id == ImageArtwork.id, ImageVersion.state == "active")
        if body.source or body.model_id:
            candidate = candidate.join(ImageBatch, ImageBatch.id == ImageVersion.batch_id).where(owner.scope(ImageBatch), ImageBatch.state == "succeeded")
            if body.model_id:
                candidate = candidate.where(ImageBatch.model_id == body.model_id)
            if body.source:
                candidate = candidate.where(ImageBatch.source == body.source)
        matches = candidate.correlate(ImageArtwork)
        if body.favorite is None:
            query = query.where(matches.exists())
        else:
            # A work with both starred and unstarred versions belongs only in
            # the starred group. Apply the same source/model filters to both.
            starred = matches.where(_favorite(owner)).exists()
            query = query.where(starred) if body.favorite else query.where(matches.exists(), ~starred)
    if body.since:
        query = query.where(ImageArtwork.updated_at >= body.since)
    if body.until:
        query = query.where(ImageArtwork.updated_at < body.until)
    refresh = False
    if page.before:
        refresh = bool(await db.scalar(select(query.where(ImageArtwork.updated_at > page.snapshot).exists())))
        query = query.where(tuple_(ImageArtwork.updated_at, ImageArtwork.id) < page.before)
    rows = (await db.execute(query.where(ImageArtwork.updated_at <= page.snapshot).order_by(ImageArtwork.updated_at.desc(), ImageArtwork.id.desc()).limit(body.limit + 1))).mappings().all()
    items = [dict(row) for row in rows[: body.limit]]
    cursor = page.cursor(items[-1]["updated_at"], items[-1]["id"]) if len(rows) > body.limit else None
    return {"items": items, "next_cursor": cursor, "refresh_available": refresh}


def _dimension(owner: Owner, name: str) -> Any:
    flat = (
        select(ImageBatch.images[ImageVersion.output_index][name].as_integer())
        .where(owner.scope(ImageBatch), ImageBatch.id == ImageVersion.batch_id, ImageBatch.state == "succeeded")
        .correlate(ImageVersion)
        .scalar_subquery()
    )
    return case((ImageVersion.output["kind"].astext == "flat", flat), else_=ImageVersion.output["canvas"][name].as_integer()).label(name)


async def versions(db: AsyncSession, owner: Owner, work: ImageArtwork, parent: str | None, cursor: str | None, limit: int = 20) -> dict[str, Any]:
    page = Page(owner, ["versions", work.id, parent, limit], cursor)
    child, ancestor, earlier = aliased(ImageVersion), aliased(ImageVersion), aliased(ImageVersion)
    children = select(func.count()).select_from(child).where(owner.scope(child), child.parent_version_id == ImageVersion.id, child.state == "active").correlate(ImageVersion).scalar_subquery()
    removed = select(ancestor.id).where(owner.scope(ancestor), ancestor.id == ImageVersion.parent_version_id, ancestor.state == "removed").correlate(ImageVersion).exists()
    # A tombstone retains its number. Removing V2 must never rename V3.
    number = (
        select(func.count())
        .select_from(earlier)
        .where(owner.scope(earlier), earlier.artwork_id == work.id, tuple_(earlier.created_at, earlier.id) <= tuple_(ImageVersion.created_at, ImageVersion.id))
        .correlate(ImageVersion)
        .scalar_subquery()
    )
    query = select(
        ImageVersion.id,
        ImageVersion.parent_version_id,
        ImageVersion.operation,
        ImageVersion.created_at,
        ImageVersion.output_index,
        ImageVersion.batch_id,
        ImageVersion.output["kind"].astext.label("kind"),
        number.label("number"),
        _dimension(owner, "width"),
        _dimension(owner, "height"),
        removed.label("parent_removed"),
        children.label("child_count"),
        _favorite(owner).label("favorite"),
        version_file(owner, "thumbnail").label("thumbnail_file_id"),
        func.coalesce(version_file(owner, "flat"), version_file(owner, "export")).label("file_id"),
    ).where(owner.scope(ImageVersion), ImageVersion.artwork_id == work.id, ImageVersion.state == "active", ImageVersion.created_at <= page.snapshot)
    if parent:
        await owner.version(db, work.id, parent)
        query = query.where(ImageVersion.parent_version_id == parent)
    if page.before:
        query = query.where(tuple_(ImageVersion.created_at, ImageVersion.id) < page.before)
    rows = (await db.execute(query.order_by(ImageVersion.created_at.desc(), ImageVersion.id.desc()).limit(limit + 1))).mappings().all()
    items = [dict(row) for row in rows[:limit]]
    next_cursor = page.cursor(items[-1]["created_at"], items[-1]["id"]) if len(rows) > limit else None
    return {"items": items, "next_cursor": next_cursor, "refresh_available": work.updated_at > page.snapshot}


async def detail(db: AsyncSession, owner: Owner, artwork_id: str) -> dict[str, Any]:
    # Render publication also locks this row. Keep the cover, page of
    # versions and ETag consistent across the two READ COMMITTED queries.
    work = await owner.work(db, artwork_id, lock="share")
    summary = (await db.execute(_cover(owner, work))).mappings().one()
    return {**summary, "versions": await versions(db, owner, work, None, None)}
