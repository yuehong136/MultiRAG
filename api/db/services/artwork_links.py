"""Atomic association of paid outputs. Recovery has no dependency on a model client."""

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, delete, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from api.db.db_models import ImageArtwork, ImageArtworkCommand, ImageBatch, ImageEditDraft, ImageEditItem, ImageLayoutDraft, ImageVersion, ImageVersionRef, async_db_connection
from api.db.services.artwork_store import Owner, enabled, missing, now, published_file, touch
from api.db.services.image_request import GenerationRequest, ImageGenerationError
from api.media.artwork_protocol import split_output
from api.media.model_use import IMAGE_WINDOW

_log = logging.getLogger(__name__)


async def reserve_link(db: AsyncSession, owner: Owner, body: GenerationRequest, batch: ImageBatch) -> None:
    context = body.artwork_context
    if not context:
        return
    owner.require("write")
    work = await owner.work(db, context.artwork_id, lock=True) if context.artwork_id else await owner.create_work(db)
    ids = sorted({item.version_id for item in context.inputs if item.version_id})
    if ids:
        versions = {row.id: row for row in await db.scalars(owner.rows(ImageVersion).where(ImageVersion.state == "active", ImageVersion.id.in_(ids)).order_by(ImageVersion.id).with_for_update())}
        for item in context.inputs:
            if item.version_id:
                version = versions.get(item.version_id)
                if not version or (item.role == "base" and work.id != version.artwork_id):
                    raise missing()
                if await published_file(db, owner, version) != item.file_id:
                    raise ImageGenerationError("invalid_version_file")
    command = owner.command(db, work.id, body.request_id, body.fingerprint, context.operation, batch_id=batch.id, parent=context.parent_version_id, state="pending")
    await db.flush()
    for index, item in enumerate(context.inputs):
        owner.ref(db, item.role, item.file_id, index, command=command.id, source=item.version_id)
    if body.mask_file_id:
        owner.ref(db, "mask", body.mask_file_id, command=command.id)


async def attach_links(db: AsyncSession, owner: Owner, items: list[dict[str, Any]]) -> None:
    if not items:
        return
    batches = {item["id"]: item for item in items}
    # Retain the classification after discard, but link only a live candidate
    # back to its own private draft. Joining by draft PK avoids scanning JSON.
    cmd, draft = ImageArtworkCommand, ImageLayoutDraft
    backgrounds = (
        select(cmd.batch_id, draft.artwork_id, draft.base_version_id, draft.id)
        .select_from(cmd)
        .outerjoin(
            draft,
            and_(
                owner.scope(draft),
                draft.id == cmd.result["draft_id"].astext,
                draft.artwork_id == cmd.artwork_id,
                draft.base_version_id == cmd.parent_version_id,
                draft.candidate["batch_id"].astext == cmd.batch_id,
            ),
        )
        .where(owner.scope(cmd), cmd.batch_id.in_(batches), cmd.operation == "background")
    )
    layouts = enabled(owner.tenant_id, "layouts")
    for batch_id, artwork_id, base_id, draft_id in await db.execute(backgrounds):
        batches[batch_id]["background_candidate"] = True
        if layouts and draft_id:
            batches[batch_id]["layout_target"] = {"artwork_id": artwork_id, "version_id": base_id, "draft_id": draft_id}
    # Keep paid edit trials classified even after discard, draft or work deletion.
    newer = aliased(ImageEditItem)
    superseded = (
        select(newer.id)
        .where(
            newer.draft_id == ImageEditItem.draft_id,
            newer.task_id == ImageEditItem.task_id,
            newer.owner_id == ImageEditItem.owner_id,
            newer.tenant_id == ImageEditItem.tenant_id,
            tuple_(newer.created_at, newer.id) > tuple_(ImageEditItem.created_at, ImageEditItem.id),
        )
        .exists()
    )
    active_task = ImageEditDraft.content["tasks"].contains(func.jsonb_build_array(func.jsonb_build_object("id", ImageEditItem.task_id)))
    jobs = (
        select(cmd.batch_id, ImageEditDraft.artwork_id, ImageEditDraft.base_version_id, ImageEditDraft.id, ImageEditItem.task_id, ImageEditItem.state)
        .select_from(cmd)
        .outerjoin(ImageEditItem, and_(owner.scope(ImageEditItem), ImageEditItem.batch_id == cmd.batch_id))
        .outerjoin(ImageEditDraft, and_(owner.scope(ImageEditDraft), ImageEditDraft.id == ImageEditItem.draft_id, ImageEditDraft.artwork_id == cmd.artwork_id, active_task, ~superseded))
        .where(owner.scope(cmd), cmd.batch_id.in_(batches), cmd.operation == "edit_item")
    )
    edits = enabled(owner.tenant_id, "edits")
    for batch_id, artwork_id, base_id, draft_id, task_id, item_state in await db.execute(jobs):
        trial = batches[batch_id]
        trial["edit_candidate"] = True
        # Provider instructions include generated annotation coordinates. They
        # belong in the private session, not in the gallery's prompt controls.
        trial["prompt"] = ""
        if edits and draft_id and item_state not in {"discarded", "removed"}:
            trial["edit_target"] = {"artwork_id": artwork_id, "version_id": base_id, "edit_id": draft_id, "task_id": task_id}
    if not enabled(owner.tenant_id):
        return
    commands = await db.scalars(owner.rows(ImageArtworkCommand).where(ImageArtworkCommand.batch_id.in_(batches), ImageArtworkCommand.state.in_(["pending", "degraded"])))
    for row in commands:
        if row.batch_id is None:
            continue
        item = batches[row.batch_id]
        state = "degraded" if item["state"] in ("failed", "unknown") else row.state
        item["artwork"] = {"id": row.artwork_id, "version_ids": [], "link_state": state}

    # A paid command can have several outputs. Imports, on the other hand,
    # can arrive one candidate at a time. Read the actual indexed versions
    # so removing one output never renumbers or hides another.
    query = (
        select(ImageVersion.batch_id, ImageVersion.artwork_id, ImageVersion.output_index, ImageVersion.id, ImageVersion.state)
        .where(owner.scope(ImageVersion), ImageVersion.batch_id.in_(batches), ImageVersion.output_index.is_not(None))
        .order_by(ImageVersion.batch_id, ImageVersion.output_index)
    )
    for batch_id, work, index, version_id, status in await db.execute(query):
        item = batches[batch_id]
        count = 1 if item["params"].get("layer_decomposition") else len(item["images"])
        if not 0 <= index < count:
            continue
        link = item.get("artwork")
        if not link or len(link["version_ids"]) != count:
            link = item["artwork"] = {"id": work, "link_state": "ready", "version_ids": [None] * count}
        if status == "active":
            link["version_ids"][index] = version_id
        else:
            link.setdefault("removed_indexes", []).append(index)


async def lock_link(db: AsyncSession, owner: Owner, batch_id: str) -> tuple[ImageArtworkCommand, ImageArtwork] | None:
    command = await db.scalar(owner.rows(ImageArtworkCommand).where(ImageArtworkCommand.batch_id == batch_id, ImageArtworkCommand.state == "pending"))
    if not command:
        return None
    work = await owner.work(db, command.artwork_id, pending=True, lock=True)
    if command.parent_version_id:
        await owner.version(db, work.id, command.parent_version_id, lock=True)
    return command, work


async def finish_link(db: AsyncSession, owner: Owner, command: ImageArtworkCommand, state: str, ids: list[str]) -> None:
    command.state = state
    suggestions = command.result.get("suggestions") if state == "ready" and command.operation == "split" else None
    command.result = {"version_ids": ids, **({"suggestions": suggestions} if suggestions else {})}
    command.updated_at = now()
    await db.execute(delete(ImageVersionRef).where(owner.scope(ImageVersionRef), ImageVersionRef.command_id == command.id))


async def _associate(db: AsyncSession, owner: Owner, batch: ImageBatch, command: ImageArtworkCommand, work: ImageArtwork) -> None:
    if not batch.saved or not batch.images or len(batch.images) > 100:
        await finish_link(db, owner, command, "degraded", [])
        return
    inputs = list(await db.scalars(owner.rows(ImageVersionRef).where(ImageVersionRef.command_id == command.id).order_by(ImageVersionRef.ordinal)))
    outputs = [split_output(batch.images)] if command.operation == "split" else [{"kind": "flat", "file_id": item["id"]} for item in batch.images]
    versions = []
    for index, output in enumerate(outputs):
        version = await owner.append(db, work, command.operation, output, parent=command.parent_version_id, batch_id=batch.id, index=index, inputs=inputs)
        versions.append(version.id)
    touch(work)
    await finish_link(db, owner, command, "ready", versions)


async def publish_link(db: AsyncSession, owner: Owner, batch: ImageBatch, locked: tuple[ImageArtworkCommand, ImageArtwork] | None) -> None:
    if not locked:
        return
    # Flush the paid result outside the savepoint. The durable reservation and
    # its input refs survive a rollback of just the version publication.
    await db.flush()
    try:
        async with db.begin_nested():
            await _associate(db, owner, batch, *locked)
    except Exception as exc:
        _log.warning("Deferred image version publication error=%s", type(exc).__name__)


async def repair_link(tenant_id: str, owner_id: str, batch_id: str) -> None:
    owner = Owner(tenant_id, owner_id)
    async with async_db_connection() as db:
        await owner.lock(db)
        locked = await lock_link(db, owner, batch_id)
        if not locked:
            return
        command, _ = locked
        batch = await db.scalar(select(ImageBatch).where(owner.scope(ImageBatch), ImageBatch.id == batch_id).with_for_update())
        if batch and batch.state == "succeeded":
            await publish_link(db, owner, batch, locked)
        elif not batch or batch.state not in ("queued", "running") or batch.created_at < now() - IMAGE_WINDOW:
            await finish_link(db, owner, command, "degraded", [])
        else:
            command.updated_at = now()
        await db.commit()


async def repair_pending() -> None:
    async with async_db_connection() as db:
        due = (
            await db.execute(
                select(ImageArtworkCommand.tenant_id, ImageArtworkCommand.owner_id, ImageArtworkCommand.batch_id)
                .where(ImageArtworkCommand.state == "pending", ImageArtworkCommand.updated_at < now() - timedelta(seconds=10))
                .order_by(ImageArtworkCommand.updated_at)
                .limit(8)
            )
        ).all()
    for tenant_id, owner_id, batch_id in due:
        if batch_id:
            await repair_link(tenant_id, owner_id, batch_id)
