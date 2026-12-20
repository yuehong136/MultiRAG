"""One leased local row per run at a time. No task here can spend model credit."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import ImageSeries, ImageSeriesRun, ImageVersion, async_db_connection
from api.db.services import layout_delivery, series_delivery, series_drafts, series_plans, series_runs
from api.db.services.artwork_renders import _capacity, thumbnails
from api.db.services.artwork_store import Owner, enabled, enabled_tenants, now, touch
from api.db.services.file_service import RuntimeAttachmentError
from api.db.services.image_request import ImageGenerationError
from api.media.artwork_pixels import PixelError
from api.media.series_protocol import Sheet
from common.asyncio_utils import finish_owned_work

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Claim:
    owner: Owner
    key: str
    work: str
    run_id: str
    lease: str
    item: dict[str, Any]


async def _claim(owner: Owner, run_id: str) -> Claim | None:
    async with async_db_connection() as db:
        stamp = now()
        run = await db.scalar(
            owner.rows(ImageSeriesRun).where(ImageSeriesRun.id == run_id, ImageSeriesRun.state.in_(series_drafts.ACTIVE), ImageSeriesRun.due_at <= stamp).with_for_update(skip_locked=True)
        )
        if not run or not enabled(owner.tenant_id, "series"):
            return None
        # A lost worker can only have committed the old state OR the whole row.
        item = next(i for i in run.items if i["state"] in series_drafts.ACTIVE)
        work = await db.scalar(select(ImageSeries.artwork_id).where(owner.scope(ImageSeries), ImageSeries.id == run.series_id))
        if not work:
            return None
        busy = dict(item, state="running", attempts=item["attempts"] + 1)
        run.items = [busy if i is item else i for i in run.items]
        run.lease = uuid4().hex
        run.due_at = stamp + timedelta(minutes=4)
        run.state = "running"
        claim = Claim(owner, run.series_id, work, run.id, run.lease, busy)
        await db.commit()
        return claim


def _finish(run: ImageSeriesRun, claim: Claim, outputs: list[dict[str, Any]], error: str | None) -> None:
    done = dict(claim.item, state="failed" if error else "complete", outputs=outputs, error=error)
    run.items = [done if item["id"] == done["id"] else item for item in run.items]
    remaining = {item["state"] for item in run.items}
    run.lease = None
    run.due_at = now() if "queued" in remaining else None
    run.state = "queued" if run.due_at else "complete" if remaining == {"complete"} else "failed" if remaining == {"failed"} else "partial"


async def _view(db: AsyncSession, claim: Claim, run: ImageSeriesRun) -> series_plans.Snapshot:
    owner = claim.owner
    series = await series_drafts.get(db, owner, claim.work, claim.key)
    if series.revision != run.revision:
        raise ImageGenerationError("draft_changed", 412)
    row = next(i for i in Sheet.model_validate(series.content).rows if i.id == claim.item["id"])
    view = await series_plans.snapshot(db, owner, series, row)
    if view.identity() != claim.item["identity"] or set(row.selected) != claim.item["cells"].keys():
        raise ImageGenerationError("asset_changed", 409)
    return view


async def _publish(db: AsyncSession, claim: Claim, boards: list[series_delivery.Staged], files: list[str]) -> list[str]:
    owner = claim.owner
    await owner.lock(db)
    artwork = await owner.work(db, claim.work, lock=True)
    run = await series_runs.get(db, owner, claim.key, claim.run_id, lock=True)
    if run.lease != claim.lease:
        return []
    view = await _view(db, claim, run)
    await series_delivery.ensure_live(db, owner, claim.work, [i.output for i in boards if not i.board])
    seq = await db.scalar(select(func.count()).select_from(ImageVersion).where(owner.scope(ImageVersion), ImageVersion.artwork_id == claim.work)) or 0
    outputs = []
    for staged in boards:
        output = staged.output
        if staged.board:
            version = await layout_delivery.publish_board(db, owner, artwork, view.parent, staged.board)
            seq += 1
            output = dict(output, version_id=version, number=seq)
        outputs.append(output)
    if files:
        touch(artwork)
    _finish(run, claim, outputs, None)
    await db.commit()
    files.clear()
    return [o["version_id"] for o in outputs if not o["reused"]]


async def _process(claim: Claim) -> list[str]:
    owner = claim.owner
    async with async_db_connection() as db:
        run = await series_runs.get(db, owner, claim.key, claim.run_id)
        view = await _view(db, claim, run)
        prior = await series_delivery.reusable(db, owner, claim.work, run, claim.item)
        await db.commit()
        files: list[str] = []
        try:
            boards = await finish_owned_work(asyncio.to_thread(series_delivery.prepare, owner, view, claim.item, prior, files))
            return await _publish(db, claim, boards, files)
        finally:
            if files:
                await finish_owned_work(layout_delivery._compensate(db, owner, files))


async def _failed(claim: Claim, code: str) -> None:
    async with async_db_connection() as db:
        run = await db.scalar(claim.owner.rows(ImageSeriesRun).where(ImageSeriesRun.id == claim.run_id, ImageSeriesRun.lease == claim.lease).with_for_update())
        if run:
            _finish(run, claim, [], code)
            await db.commit()


async def dispatch(owner: Owner, run_id: str) -> None:
    while True:
        published: list[str] = []
        async with _capacity:
            claim = await _claim(owner, run_id)
            if not claim:
                return
            try:
                published = await _process(claim)
            except PixelError as exc:
                await _failed(claim, str(exc))
            except RuntimeAttachmentError:
                await _failed(claim, "source_unavailable")
            except ImageGenerationError as exc:
                await _failed(claim, exc.code)
            except Exception as exc:
                _log.warning("Local image series row failed error=%s", type(exc).__name__)
                await _failed(claim, "series_render_failed")
        # A thumbnail owns its own semaphore slot and must never roll back a published row.
        if published:
            try:
                await thumbnails(owner, published)
            except Exception as exc:
                _log.warning("Series thumbnails deferred error=%s", type(exc).__name__)


async def recover_once() -> None:
    allowed = enabled_tenants("series")
    if allowed == frozenset():
        return
    query = (
        select(ImageSeriesRun.tenant_id, ImageSeriesRun.owner_id, ImageSeriesRun.id)
        .where(ImageSeriesRun.state.in_(series_drafts.ACTIVE), ImageSeriesRun.due_at <= now())
        .order_by(ImageSeriesRun.due_at)
        .limit(2)
    )
    if allowed is not None:
        query = query.where(ImageSeriesRun.tenant_id.in_(allowed))
    async with async_db_connection() as db:
        due = (await db.execute(query)).all()
    for tenant, user, run_id in due:
        await dispatch(Owner(tenant, user), run_id)


async def recover_series() -> None:
    while True:
        try:
            await recover_once()
        except Exception as exc:
            _log.warning("Image series recovery deferred error=%s", type(exc).__name__)
        await asyncio.sleep(5)
