"""Durable local-only series submissions. A replay never queues failed rows implicitly."""

from datetime import UTC
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import ImageSeries, ImageSeriesRun, ImageVersion
from api.db.services import layout_drafts, series_drafts, series_plans
from api.db.services.artwork_store import Owner, digest, missing, now
from api.db.services.image_request import ImageGenerationError
from api.media.layout_protocol import SIZES
from api.media.series_protocol import RetryRow, Sheet, StartRun


async def get(db: AsyncSession, owner: Owner, key: str, run_id: str, *, lock: bool = False) -> ImageSeriesRun:
    owner.require("series")
    query = owner.rows(ImageSeriesRun).where(ImageSeriesRun.series_id == key, ImageSeriesRun.id == run_id).execution_options(populate_existing=True)
    run = await db.scalar(query.with_for_update() if lock else query)
    if not run:
        raise missing()
    if any(i["pins"] for i in run.items):
        owner.require("project_assets")
    return run


async def status(db: AsyncSession, owner: Owner, work: str, key: str, run_id: str) -> dict[str, Any]:
    await series_drafts.get(db, owner, work, key)
    run = await get(db, owner, key, run_id)
    ids = [out["version_id"] for i in run.items for out in i["outputs"]]
    available = set(await db.scalars(select(ImageVersion.id).where(owner.scope(ImageVersion), ImageVersion.artwork_id == work, ImageVersion.state == "active", ImageVersion.id.in_(ids))))
    items = []
    for row in run.items:
        item = {k: row[k] for k in ("id", "alias", "state", "error", "attempts")}
        item["selected"] = [slot for slot in SIZES if slot in row["cells"]]
        item["outputs"] = [{k: v for k, v in out.items() if k not in {"file_id", "spec", "input"}} | {"available": out["version_id"] in available} for out in row["outputs"]]
        items.append(item)
    return {
        "id": run.id,
        "revision": run.revision,
        "created_at": run.created_at.astimezone(UTC),
        "state": run.state,
        "items": items,
        "manifest_digest": digest([work, key, run.id, items]),
        "provider_calls": 0,
        "estimated_cost_usd": 0,
    }


async def _enqueue(db: AsyncSession, owner: Owner, series: ImageSeries, command: StartRun) -> ImageSeriesRun:
    if series.revision != command.revision:
        raise layout_drafts.changed()
    rows = [r for r in Sheet.model_validate(series.content).rows if r.selected]
    if not rows or {r.id for r in rows} != command.plans.keys():
        raise ImageGenerationError("series_selection", 409)
    items = []
    for row in rows:
        view = await series_plans.snapshot(db, owner, series, row)
        items.append(series_plans.authorize(view, command.plans[row.id]))
    plan = digest(["series", series.id, series.revision, items, 0])
    existing = await db.scalar(owner.rows(ImageSeriesRun).where(ImageSeriesRun.series_id == series.id, ImageSeriesRun.plan_digest == plan))
    if existing:
        return existing
    await series_drafts.idle(db, owner, series.id)
    stamp = now()
    run = ImageSeriesRun(**owner.keys(), id=uuid4().hex, series_id=series.id, revision=series.revision, plan_digest=plan, state="queued", created_at=stamp, due_at=stamp, items=items)
    db.add(run)
    return run


async def start(db: AsyncSession, owner: Owner, work: str, key: str, command: StartRun) -> str:
    owner.require("series")
    marker = digest(["series_run", work, key, command.model_dump()])
    if replay := await owner.replay(db, command.request_id, marker):
        return str(replay.result["run_id"])
    series = await series_drafts.get(db, owner, work, key, lock=True)
    run = await _enqueue(db, owner, series, command)
    owner.command(db, work, command.request_id, marker, "series_run", result={"series_id": series.id, "run_id": run.id})
    await db.commit()
    return run.id


async def retry(db: AsyncSession, owner: Owner, work: str, key: str, run_id: str, command: RetryRow) -> None:
    owner.require("series")
    marker = digest(["series_retry", work, key, run_id, command.model_dump()])
    if await owner.replay(db, command.request_id, marker):
        return
    series = await series_drafts.get(db, owner, work, key, lock=True)
    await series_drafts.idle(db, owner, key)
    run = await get(db, owner, key, run_id, lock=True)
    if run.revision != series.revision:
        raise layout_drafts.changed()
    failed = next((row for row in run.items if row["id"] == command.row_id and row["state"] == "failed"), None)
    if not failed:
        raise ImageGenerationError("series_retry_failed_only", 409)
    run.items = [dict(row, state="queued", error=None) if row is failed else row for row in run.items]
    run.state, run.due_at = "queued", now()
    owner.command(db, work, command.request_id, marker, "series_retry", result={"series_id": series.id, "run_id": run.id})
    await db.commit()
