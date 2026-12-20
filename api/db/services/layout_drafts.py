"""Private working copies. The published parent is the only authority for editable sources."""

from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import ImageBatch, ImageLayoutDraft, ImageVersion
from api.db.services.artwork_store import Owner, digest, missing, now
from api.db.services.image_generation_service import _state
from api.db.services.image_request import ImageGenerationError
from api.media.artwork_protocol import Layers
from api.media.layout_protocol import Decide, DraftState, NewDraft, SaveDraft


def etag(row: ImageLayoutDraft) -> str:
    return f'"draft-{row.id}-{row.revision}"'


def changed() -> ImageGenerationError:
    return ImageGenerationError("draft_changed", 412)


def check(row: ImageLayoutDraft, match: str | None) -> None:
    if not match:
        raise ImageGenerationError("draft_revision_required", 428)
    if match != etag(row):
        raise changed()


def touch(row: ImageLayoutDraft) -> None:
    row.revision += 1
    row.updated_at = now()
    row.offer = {}


async def get(db: AsyncSession, owner: Owner, work: str, draft_id: str, *, lock: bool = False) -> ImageLayoutDraft:
    owner.require("layouts")
    if lock:
        await owner.lock(db)
    await owner.work(db, work, lock=lock)
    query = owner.rows(ImageLayoutDraft).execution_options(populate_existing=True).where(ImageLayoutDraft.artwork_id == work, ImageLayoutDraft.id == draft_id)
    row = await db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)
    if row is None:
        raise missing()
    await owner.version(db, work, row.base_version_id, lock=lock)
    return row


def _state_from_parent(parent: ImageVersion, state: DraftState) -> dict[str, Any]:
    body = state.model_dump()
    if parent.output["kind"] == "flat" and state.output is None:
        return body
    if parent.output["kind"] != "layers" or not state.output or not state.output.preserves(Layers.model_validate(parent.output)):
        raise ImageGenerationError("immutable_layer_source")
    output = state.output.model_dump(exclude_none=True)
    by_id = {item["layer_id"]: item for item in output["layers"]}
    output["layers"] = [by_id[layer["layer_id"]] for layer in parent.output["layers"]]
    body["output"] = output
    return body


async def candidate_batch(db: AsyncSession, owner: Owner, row: ImageLayoutDraft) -> ImageBatch | None:
    if not row.candidate:
        return None
    return await db.scalar(select(ImageBatch).where(owner.scope(ImageBatch), ImageBatch.id == row.candidate["batch_id"], ImageBatch.state != "removed").execution_options(populate_existing=True))


async def candidate_info(db: AsyncSession, owner: Owner, row: ImageLayoutDraft) -> dict[str, Any] | None:
    if not row.candidate:
        return None
    batch = await candidate_batch(db, owner, row)
    status = _state(batch) if batch else "removed"
    if batch and status == "succeeded" and (len(batch.images) != 1 or batch.input_ids or batch.mask_file_id):
        status = "invalid"
    return {
        "id": row.candidate["id"],
        "batch_id": batch.id if batch else None,
        "state": status,
        "accepted": row.candidate["accepted"],
        "stale": not row.candidate["accepted"] and row.candidate["revision"] != row.revision,
        "provider": batch.provider if batch else None,
        "model_name": batch.model_name if batch else None,
    }


async def body(db: AsyncSession, owner: Owner, row: ImageLayoutDraft) -> dict[str, Any]:
    return {
        "id": row.id,
        "base_version_id": row.base_version_id,
        "revision": row.revision,
        "updated_at": row.updated_at.isoformat(),
        "state": row.content,
        "candidate": await candidate_info(db, owner, row),
    }


async def list_drafts(db: AsyncSession, owner: Owner, work: str, base: str) -> dict[str, Any]:
    owner.require("layouts")
    await owner.work(db, work)
    await owner.version(db, work, base)
    query = (
        select(ImageLayoutDraft.id, ImageLayoutDraft.updated_at, ImageLayoutDraft.revision)
        .where(owner.scope(ImageLayoutDraft), ImageLayoutDraft.artwork_id == work, ImageLayoutDraft.base_version_id == base)
        .order_by(ImageLayoutDraft.updated_at.desc(), ImageLayoutDraft.id.desc())
    )
    rows = (await db.execute(query.limit(50))).mappings().all()
    return {"items": [dict(item) for item in rows]}


async def create(db: AsyncSession, owner: Owner, work: str, command: NewDraft) -> ImageLayoutDraft:
    owner.require("layouts")
    fingerprint = digest(["draft", work, command.model_dump()])
    if previous := await owner.replay(db, command.request_id, fingerprint):
        return await get(db, owner, work, previous.result["draft_id"])
    await owner.work(db, work, lock=True)
    parent = await owner.version(db, work, command.base_version_id, lock=True)
    ids = list(await db.scalars(select(ImageLayoutDraft.id).where(owner.scope(ImageLayoutDraft), ImageLayoutDraft.artwork_id == work, ImageLayoutDraft.base_version_id == parent.id).limit(50)))
    if ids and not command.fork:
        raise changed()
    if len(ids) >= 50:
        raise ImageGenerationError("draft_limit", 409)
    row = ImageLayoutDraft(id=uuid4().hex, **owner.keys(), artwork_id=work, base_version_id=parent.id, updated_at=now(), content=_state_from_parent(parent, command.state))
    db.add(row)
    owner.command(db, work, command.request_id, fingerprint, "draft", parent=parent.id, result={"draft_id": row.id})
    await db.commit()
    return row


async def save(db: AsyncSession, owner: Owner, work: str, draft: str, command: SaveDraft, match: str | None) -> ImageLayoutDraft:
    row = await get(db, owner, work, draft, lock=True)
    check(row, match)
    parent = await owner.version(db, work, row.base_version_id)
    content = _state_from_parent(parent, command.state)
    if content != row.content:
        row.content = content
        touch(row)
    await db.commit()
    return row


async def remove(db: AsyncSession, owner: Owner, work: str, draft: str, match: str | None) -> None:
    row = await get(db, owner, work, draft, lock=True)
    check(row, match)
    if (await candidate_info(db, owner, row) or {}).get("state") in {"queued", "running"}:
        raise ImageGenerationError("artwork_busy", 409)
    await db.delete(row)
    await db.commit()


async def decide(db: AsyncSession, owner: Owner, work: str, draft: str, command: Decide, match: str | None) -> ImageLayoutDraft:
    row = await get(db, owner, work, draft, lock=True)
    check(row, match)
    current = await candidate_info(db, owner, row)
    if not current or current["id"] != command.candidate_id:
        raise missing()
    if command.decision == "discard":
        if current["state"] in {"queued", "running"}:
            raise ImageGenerationError("artwork_busy", 409)
        row.candidate = {}
    else:
        if current["state"] != "succeeded" or current["accepted"]:
            raise ImageGenerationError("candidate_unavailable", 409)
        if command.decision == "accept" and current["stale"]:
            raise changed()
        row.candidate = {**row.candidate, "revision": row.revision + 1, "accepted": command.decision == "accept"}
    touch(row)
    await db.commit()
    return row
