"""Private, revision-checked series sheets. The immutable template is their authority."""

from datetime import UTC
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import ImageSeries, ImageSeriesRun
from api.db.services import layout_drafts, project_assets
from api.db.services.artwork_store import Owner, digest, missing, now, touch
from api.db.services.image_request import ImageGenerationError
from api.media.artwork_pixels import PixelError
from api.media.layout_protocol import SIZES, DraftState
from api.media.series_binding import decoration_ids, validate_row
from api.media.series_protocol import DataRow, NewSeries, Sheet
from api.media.template_binding import check_size

ACTIVE = ("queued", "running")


def etag(row: ImageSeries) -> str:
    return f'"series-{row.revision}"'


def check(row: ImageSeries, match: str | None) -> None:
    if not match:
        raise ImageGenerationError("draft_revision_required", 428)
    if match != etag(row):
        raise layout_drafts.changed()


async def get(db: AsyncSession, owner: Owner, work: str, key: str, *, lock: bool = False) -> ImageSeries:
    owner.require("series")
    await owner.work(db, work)
    query = owner.rows(ImageSeries).where(ImageSeries.id == key, ImageSeries.artwork_id == work).execution_options(populate_existing=True)
    row = await db.scalar(query.with_for_update() if lock else query)
    if not row:
        raise missing()
    return row


async def list_sheets(db: AsyncSession, owner: Owner, work: str) -> dict[str, Any]:
    owner.require("series")
    await owner.work(db, work)
    query = (
        select(
            ImageSeries.id,
            ImageSeries.template_id,
            ImageSeries.content["name"].astext.label("name"),
            func.jsonb_array_length(ImageSeries.content["rows"]).label("count"),
            ImageSeries.updated_at,
            ImageSeries.revision,
        )
        .where(owner.scope(ImageSeries), ImageSeries.artwork_id == work)
        .order_by(ImageSeries.updated_at.desc(), ImageSeries.id)
    )
    return {"items": [dict(item) for item in (await db.execute(query.limit(50))).mappings()]}


async def describe(db: AsyncSession, owner: Owner, row: ImageSeries) -> dict[str, Any]:
    template = await layout_drafts.template_row(db, owner, row.artwork_id, row.template_id)
    state = DraftState.model_validate(template.content)
    if not state.template:
        raise missing()
    sheet = Sheet.model_validate(row.content)
    if any(item.assets() for item in sheet.rows):
        owner.require("project_assets")
    active = decoration_ids(state)
    fields = [{"id": f.layer_id, "role": f.role, "value": f.caption.value, "overrides": f.overrides, "movable": f.movable} for f in state.template.fields]
    objects = [{"id": item.layer_id, "z_index": item.z_index, "visible": item.visible} for item in state.output.layers if item.layer_id in active] if state.output else []
    runs = (
        select(ImageSeriesRun.id, ImageSeriesRun.revision, ImageSeriesRun.state, ImageSeriesRun.created_at)
        .where(owner.scope(ImageSeriesRun), ImageSeriesRun.series_id == row.id)
        .order_by(ImageSeriesRun.created_at.desc(), ImageSeriesRun.id.desc())
    )
    return {
        "id": row.id,
        "artwork_id": row.artwork_id,
        "template_id": template.id,
        "template_name": template.name,
        "base_version_id": template.base_version_id,
        "fields": fields,
        "objects": objects,
        "layered": bool(state.output),
        "has_background": bool(template.background_batch_id),
        "protected_count": len(state.template.protected_ids),
        "sheet": row.content,
        "revision": row.revision,
        "updated_at": row.updated_at.astimezone(UTC),
        "runs": [dict(item) for item in (await db.execute(runs.limit(50))).mappings()],
    }


async def _content(db: AsyncSession, owner: Owner, work: str, template: DraftState, sheet: Sheet) -> dict[str, Any]:
    try:
        content = sheet.model_dump()
        check_size(content)
        for row in sheet.rows:
            validate_row(template, row)
    except PixelError as exc:
        raise ImageGenerationError(str(exc)) from None
    await project_assets.resolve(db, owner, work, sheet.rows)
    return content


async def idle(db: AsyncSession, owner: Owner, key: str) -> None:
    if await db.scalar(select(ImageSeriesRun.id).where(owner.scope(ImageSeriesRun), ImageSeriesRun.series_id == key, ImageSeriesRun.state.in_(ACTIVE)).limit(1)):
        raise ImageGenerationError("series_busy", 409)


async def create(db: AsyncSession, owner: Owner, work: str, command: NewSeries) -> ImageSeries:
    owner.require("series")
    marker = digest(["series", work, command.model_dump()])
    if previous := await owner.replay(db, command.request_id, marker):
        return await get(db, owner, work, previous.result["series_id"])
    artwork = await owner.work(db, work, lock=True)
    frozen = await layout_drafts.template_row(db, owner, work, command.template_id)
    await owner.version(db, work, frozen.base_version_id)
    count = await db.scalar(select(func.count()).select_from(ImageSeries).where(owner.scope(ImageSeries), ImageSeries.artwork_id == work))
    if count and count >= 50:
        raise ImageGenerationError("series_limit", 409)
    sheet = command.sheet or Sheet(name=frozen.name, rows=[DataRow(id=uuid4().hex, alias=f"{n:02d}", selected=list(SIZES)) for n in (1, 2)])
    content = await _content(db, owner, work, DraftState.model_validate(frozen.content), sheet)
    series = ImageSeries(id=uuid4().hex, **owner.keys(), artwork_id=work, template_id=frozen.id, revision=1, updated_at=now(), content=content)
    db.add(series)
    touch(artwork)
    owner.command(db, work, command.request_id, marker, "new_series", parent=frozen.base_version_id, result={"series_id": series.id})
    await db.commit()
    return series


async def save(db: AsyncSession, owner: Owner, work: str, key: str, sheet: Sheet, match: str | None) -> ImageSeries:
    await owner.lock(db)
    row = await get(db, owner, work, key, lock=True)
    check(row, match)
    await idle(db, owner, key)
    frozen = await layout_drafts.template_row(db, owner, work, row.template_id)
    if any(item.assets() for item in Sheet.model_validate(row.content).rows):
        owner.require("project_assets")
    content = await _content(db, owner, work, DraftState.model_validate(frozen.content), sheet)
    if content != row.content:
        row.content = content
        row.revision += 1
        row.updated_at = now()
    await db.commit()
    return row


async def remove(db: AsyncSession, owner: Owner, work: str, key: str, match: str | None, request_id: str) -> None:
    owner.require("series")
    marker = digest(["remove_series", work, key, match])
    if await owner.replay(db, request_id, marker):
        return
    artwork = await owner.work(db, work, lock=True)
    row = await get(db, owner, work, key, lock=True)
    check(row, match)
    await idle(db, owner, key)
    await db.execute(delete(ImageSeriesRun).where(owner.scope(ImageSeriesRun), ImageSeriesRun.series_id == key))
    await db.delete(row)
    touch(artwork)
    owner.command(db, work, request_id, marker, "remove_series")
    await db.commit()
