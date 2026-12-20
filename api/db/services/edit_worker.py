"""Dispatch only unreserved, explicitly approved items. Never repeat a batch after a crash."""

import asyncio
import logging
from uuid import uuid4

from sqlalchemy import Select, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import ImageBatch, ImageEditDraft, ImageEditItem, async_db_connection
from api.db.services import edit_drafts as drafts
from api.db.services import edit_plans as plans
from api.db.services.artwork_store import Owner, now, published_file
from api.db.services.image_generation_service import Gallery, run_reserved
from api.db.services.image_request import ImageGenerationError
from api.media.edit_pixels import EditInput
from api.media.edit_protocol import EditTask
from api.media.model_use import IMAGE_WINDOW, hold_registration
from common.asyncio_utils import finish_owned_work

_log = logging.getLogger(__name__)
_TENANT_LIMIT = 3
_RECOVERY_LIMIT = 16


async def _reserve(db: AsyncSession, owner: Owner, row: ImageEditDraft, item: ImageEditItem) -> tuple[str, EditInput]:
    owner.require("edits")
    snapshot = item.snapshot
    task = EditTask.model_validate(snapshot["task"])
    source = snapshot["source"]
    version = await owner.version(db, row.artwork_id, item.version_id, lock=True)
    if drafts.is_stale(row, item) or await published_file(db, owner, version) != source["file_id"]:
        raise ImageGenerationError("draft_changed", 412)
    model_id = snapshot["model_id"]
    if not await hold_registration(db, model_id):
        raise ImageGenerationError("model_unavailable", 404)
    config = await plans._model_info(db, owner, model_id, [task])
    price = await plans.price_for(db, owner, model_id, config, task, source)
    if any(snapshot[key] != value for key, value in price.items()):
        raise ImageGenerationError("plan_changed", 409)
    # This request has no artwork_context: publication is an explicit decision.
    key = uuid4().hex
    request = plans.request(task, model_id, source, price["provider"], key)
    batch, created = await Gallery(owner.tenant_id, owner.owner_id).reserve(db, request, commit=False)
    if not created or (batch.provider, batch.model_name) != (price["provider"], price["model_name"]):
        raise ImageGenerationError("plan_changed", 409)
    owner.command(db, row.artwork_id, key, request.fingerprint, "edit_item", parent=item.version_id, batch_id=batch.id, result={"draft_id": row.id, "item_id": item.id, "task_id": item.task_id})
    item.state = "running"
    item.batch_id = batch.id
    item.updated_at = now()
    return batch.id, EditInput(task, source["source_digest"], (source["target"][0], source["target"][1]), price["endpoint_digest"])


async def _claim(owner: Owner, run_id: str) -> tuple[str, EditInput] | bool:
    async with async_db_connection() as db:
        await owner.lock(db)
        q = owner.rows(ImageEditItem).where(ImageEditItem.run_id == run_id, ImageEditItem.state == "waiting").order_by(ImageEditItem.position).limit(1)
        item = await db.scalar(q.with_for_update())
        if not item:
            return False
        # Acquire all owner locks in the same order. Serialize only admission per tenant.
        await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended("edit-admit:" + owner.tenant_id, 0))))
        active = select(ImageEditItem.owner_id).where(ImageEditItem.tenant_id == owner.tenant_id, ImageEditItem.state == "running").limit(_TENANT_LIMIT)
        owners = list(await db.scalars(active))
        if owner.owner_id in owners or len(owners) >= _TENANT_LIMIT:
            return False
        try:
            async with db.begin_nested():
                if item.created_at < now() - IMAGE_WINDOW:
                    raise ImageGenerationError("plan_expired", 409)
                row = await db.scalar(owner.rows(ImageEditDraft).where(ImageEditDraft.id == item.draft_id))
                if not row:
                    raise ImageGenerationError("artwork_not_found", 404)
                await owner.work(db, row.artwork_id, lock=True)
                result = await _reserve(db, owner, row, item)
        except ImageGenerationError as exc:
            item.state = "cancelled" if exc.code in {"draft_changed", "plan_expired", "artwork_disabled"} else "failed"
            item.error_code = exc.code
            item.updated_at = now()
            await db.commit()
            return True
        await db.commit()
        return result


async def _reconcile(owner: Owner, batch_id: str) -> None:
    async with async_db_connection() as db:
        await owner.lock(db)
        item = await db.scalar(owner.rows(ImageEditItem).where(ImageEditItem.batch_id == batch_id, ImageEditItem.state == "running").with_for_update())
        if not item:
            return
        batch = await db.scalar(select(ImageBatch).where(owner.scope(ImageBatch), ImageBatch.id == batch_id).with_for_update())
        if batch and batch.state in {"queued", "running"}:
            if batch.created_at >= now() - IMAGE_WINDOW:
                return
            # Fence a late result before permitting a fresh explicit attempt.
            if batch.state == "queued":
                batch.state, batch.error_code = "failed", "plan_expired"
            else:
                batch.state, batch.error_code = "unknown", "outcome_unknown"
        if not batch or batch.state == "removed":
            item.state = "removed"
        elif batch.state == "succeeded" and len(batch.images) == 1:
            item.state = "ready"
        else:
            item.state = "unknown" if batch.state == "unknown" else "failed"
            item.error_code = batch.error_code or "candidate_unavailable"
        item.updated_at = now()
        if item.state == "unknown":
            await db.execute(
                update(ImageEditItem)
                .where(owner.scope(ImageEditItem), ImageEditItem.run_id == item.run_id, ImageEditItem.state == "waiting")
                .values(state="cancelled", error_code="earlier_unknown", updated_at=now())
            )
        await db.commit()


async def dispatch(owner: Owner, run_id: str) -> None:
    try:
        while True:
            claimed = await _claim(owner, run_id)
            if not claimed:
                return
            if isinstance(claimed, bool):
                continue
            batch, edit = claimed
            try:
                await run_reserved(batch, edit=edit)
            finally:
                await finish_owned_work(_reconcile(owner, batch))
    except Exception as exc:
        # The periodic pass can finish the receipt or claim an as-yet unreserved task.
        _log.error("Image edit dispatch deferred error=%s", type(exc).__name__)


def _due_runs() -> Select[tuple[str, str, str]]:
    # approve() permits one active run per owner. Count each run only once,
    # even if it still has five waiting siblings behind the running item.
    job = ImageEditItem
    runs = (
        select(job.tenant_id, job.owner_id, job.run_id, func.min(job.created_at).label("created"), func.bool_or(job.state == "running").label("busy"))
        .where(job.state.in_(drafts.ACTIVE))
        .group_by(job.tenant_id, job.owner_id, job.run_id)
        .subquery()
    )
    slot = func.row_number().over(partition_by=runs.c.tenant_id, order_by=(runs.c.busy.desc(), runs.c.created, runs.c.run_id))
    queue = select(runs, slot.label("slot")).subquery()
    # Fill a slot per tenant before a second slot. A saturated tenant must
    # never crowd other tenants out of the bounded recovery scan.
    return (
        select(queue.c.tenant_id, queue.c.owner_id, queue.c.run_id).where(~queue.c.busy, queue.c.slot <= _TENANT_LIMIT).order_by(queue.c.slot, queue.c.created, queue.c.run_id).limit(_RECOVERY_LIMIT)
    )


async def recover_once(group: asyncio.TaskGroup, inflight: set[str]) -> None:
    async with async_db_connection() as db:
        job = ImageEditItem
        done = (
            select(job.tenant_id, job.owner_id, job.batch_id)
            .join_from(job, ImageBatch, ImageBatch.id == job.batch_id)
            .where(job.state == "running", or_(ImageBatch.state.notin_(["queued", "running"]), ImageBatch.created_at < now() - IMAGE_WINDOW))
            .limit(32)
        )
        completed = (await db.execute(done)).all()
    for tenant, actor, batch in completed:
        await _reconcile(Owner(tenant, actor), batch)

    async def resume(owner: Owner, run: str) -> None:
        try:
            await dispatch(owner, run)
        finally:
            inflight.discard(run)

    if len(inflight) >= _RECOVERY_LIMIT:
        return
    async with async_db_connection() as db:
        pending = (await db.execute(_due_runs())).all()
    for tenant, actor, run in pending:
        if len(inflight) >= _RECOVERY_LIMIT:
            break
        if run not in inflight:
            group.create_task(resume(Owner(tenant, actor), run))
            inflight.add(run)


async def recover_edits() -> None:
    # A slow provider must not suspend reconciliation of other owners' receipts.
    inflight: set[str] = set()
    async with asyncio.TaskGroup() as group:
        while True:
            try:
                await recover_once(group, inflight)
            except Exception as exc:
                _log.error("Image edit recovery error=%s", type(exc).__name__)
            await asyncio.sleep(4)
