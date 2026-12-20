"""Accepting a candidate only copies a verified private result into the version graph."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import ImageBatch, ImageEditItem
from api.db.services import edit_drafts as drafts
from api.db.services.artwork_renders import verify_sources
from api.db.services.artwork_store import Owner, conflict, digest, missing, now, published_file, touch
from api.db.services.image_request import ImageGenerationError
from api.db.services.layout_drafts import changed
from api.media.edit_protocol import DecideEdits


async def _items(db: AsyncSession, owner: Owner, work: str, draft_id: str, command: DecideEdits, *, lock: bool) -> list[tuple[ImageEditItem, str | None]]:
    row = await drafts.get(db, owner, work, draft_id, lock=lock)
    if row.revision != command.revision:
        raise changed()
    by_id = {item.id: item for item in (await drafts.latest(db, owner, row)).values()}
    result: list[tuple[ImageEditItem, str | None]] = []
    for item_id in command.item_ids:
        item = by_id.get(item_id)
        if not item:
            raise missing()
        if command.decision == "cancel":
            if item.state != "waiting":
                raise ImageGenerationError("already_dispatched", 409)
            result.append((item, None))
            continue
        if item.state != "ready" or not item.batch_id:
            raise ImageGenerationError("candidate_unavailable", 409)
        if command.decision == "discard":
            result.append((item, None))
            continue
        if drafts.is_stale(row, item) and not command.accept_original:
            raise changed()
        query = select(ImageBatch).where(owner.scope(ImageBatch), ImageBatch.id == item.batch_id).execution_options(populate_existing=True)
        batch = await db.scalar(query.with_for_update() if lock else query)
        parent = await owner.version(db, work, item.version_id, lock=lock)
        source = await published_file(db, owner, parent)
        if not source or source != item.snapshot["source"]["file_id"] or not batch or batch.input_ids != [source] or batch.state != "succeeded" or not batch.saved or len(batch.images) != 1:
            raise ImageGenerationError("candidate_unavailable", 409)
        result.append((item, batch.images[0]["id"]))
    return result


async def _replay(db: AsyncSession, owner: Owner, work: str, draft_id: str, command: DecideEdits, fingerprint: str, *, lock: bool) -> dict[str, Any] | None:
    if previous := await owner.replay(db, command.request_id, fingerprint, lock=lock):
        await drafts.get(db, owner, work, draft_id)
        return previous.result
    return None


async def decide(db: AsyncSession, owner: Owner, work: str, draft_id: str, command: DecideEdits) -> dict[str, Any]:
    owner.require("edits")
    fingerprint = digest(["edit_decision", work, draft_id, command.model_dump()])
    verified = {}
    if command.decision == "accept":
        if old := await _replay(db, owner, work, draft_id, command, fingerprint, lock=False):
            return old
        initial = await _items(db, owner, work, draft_id, command, lock=False)
        verified = {item.id: file for item, file in initial}
        await db.commit()
        for file in verified.values():
            await verify_sources(owner, {"kind": "flat", "file_id": file})
    if old := await _replay(db, owner, work, draft_id, command, fingerprint, lock=True):
        return old
    current = await _items(db, owner, work, draft_id, command, lock=True)
    artwork = await owner.work(db, work, lock=True)
    versions = []
    for item, file_id in current:
        item.updated_at = now()
        if command.decision == "accept":
            if not file_id or verified.get(item.id) != file_id:
                raise conflict()
            # Even a protected regional edit produces a new full-size flat image.
            # Its vector selection belongs to the attempt, not to an invented mask upload.
            child = await owner.append(db, artwork, "edit", {"kind": "flat", "file_id": file_id}, parent=item.version_id, batch_id=item.batch_id, index=0)
            owner.ref(db, "base", item.snapshot["source"]["file_id"], version=child.id, source=item.version_id)
            item.accepted_version_id = child.id
            item.state = "accepted"
            versions.append(child.id)
        elif command.decision == "discard":
            item.state = "discarded"
        else:
            item.state = "cancelled"
    if versions:
        touch(artwork)
    result = {"draft_id": draft_id, "decision": command.decision, "item_ids": command.item_ids, "version_ids": versions}
    owner.command(db, work, command.request_id, fingerprint, "edit_decision", result=result)
    await db.commit()
    return result
