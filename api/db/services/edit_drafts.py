"""Owner-scoped edit sessions. Draft revisions track author changes, attempts have their own identities."""

from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import ImageBatch, ImageEditDraft, ImageEditItem
from api.db.services.artwork_store import Owner, digest, missing, now, published_file
from api.db.services.image_request import ImageGenerationError
from api.db.services.layout_drafts import changed
from api.media.edit_protocol import EditState, NewEdits, SaveEdits

ACTIVE = ("waiting", "running")
OPEN = (*ACTIVE, "ready")


def etag(row: ImageEditDraft) -> str:
    return f'"edits-{row.id}-{row.revision}"'


def check(row: ImageEditDraft, match: str | None) -> None:
    if not match:
        raise ImageGenerationError("draft_revision_required", 428)
    if etag(row) != match:
        raise changed()


async def get(db: AsyncSession, owner: Owner, work: str, draft_id: str, *, lock: bool = False) -> ImageEditDraft:
    owner.require("edits")
    if lock:
        await owner.lock(db)
    await owner.work(db, work, lock=lock)
    q = owner.rows(ImageEditDraft).where(ImageEditDraft.id == draft_id, ImageEditDraft.artwork_id == work).execution_options(populate_existing=True)
    row = await db.scalar(q.with_for_update() if lock else q)
    if not row:
        raise missing()
    await owner.version(db, work, row.base_version_id, lock=lock)
    return row


async def files(db: AsyncSession, owner: Owner, work: str, state: EditState) -> dict[str, str]:
    result: dict[str, str] = {}
    for version_id in sorted({t.version_id for t in state.tasks}):
        version = await owner.version(db, work, version_id)
        source = await published_file(db, owner, version)
        if not source:
            raise ImageGenerationError("edit_export_required", 409)
        result[version_id] = source
    return result


async def latest(db: AsyncSession, owner: Owner, row: ImageEditDraft) -> dict[str, ImageEditItem]:
    ids = [t["id"] for t in row.content["tasks"]]
    query = (
        owner.rows(ImageEditItem)
        .where(ImageEditItem.draft_id == row.id, ImageEditItem.task_id.in_(ids))
        .distinct(ImageEditItem.task_id)
        .order_by(ImageEditItem.task_id, ImageEditItem.created_at.desc(), ImageEditItem.id.desc())
    )
    return {item.task_id: item for item in await db.scalars(query.execution_options(populate_existing=True))}


def is_stale(row: ImageEditDraft, item: ImageEditItem) -> bool:
    task = next((t for t in row.content["tasks"] if t["id"] == item.task_id), None)
    return task != item.snapshot.get("task") or row.content["model_id"] != item.snapshot.get("model_id")


async def body(db: AsyncSession, owner: Owner, row: ImageEditDraft) -> dict[str, Any]:
    state = EditState.model_validate(row.content)
    sources = await files(db, owner, row.artwork_id, state)
    attempts = await latest(db, owner, row)
    query = select(ImageBatch.id, ImageBatch.state, ImageBatch.images).where(owner.scope(ImageBatch), ImageBatch.id.in_([item.batch_id for item in attempts.values() if item.batch_id]))
    images = {b.id: b.images[0]["id"] for b in await db.execute(query) if b.state == "succeeded" and len(b.images) == 1}
    items = []
    for item in attempts.values():
        current = item.state
        candidate = images.get(item.batch_id or "") if current == "ready" else None
        if current == "ready" and not candidate:
            current = "removed"
        items.append(
            {
                "id": item.id,
                "run_id": item.run_id,
                "task_id": item.task_id,
                "version_id": item.version_id,
                "batch_id": item.batch_id,
                "state": current,
                "file_id": candidate,
                "accepted_version_id": item.accepted_version_id,
                "revision": item.revision,
                "stale": is_stale(row, item),
                "error_code": item.error_code,
                "model_name": item.snapshot["model_name"],
                "created_at": item.created_at.isoformat(),
                "original": item.snapshot["task"] if current == "ready" and is_stale(row, item) else None,
            }
        )
    return {
        "id": row.id,
        "artwork_id": row.artwork_id,
        "base_version_id": row.base_version_id,
        "revision": row.revision,
        "updated_at": row.updated_at.isoformat(),
        "state": row.content,
        "files": sources,
        "items": items,
    }


async def list_drafts(db: AsyncSession, owner: Owner, work: str, base: str) -> dict[str, Any]:
    owner.require("edits")
    await owner.work(db, work)
    await owner.version(db, work, base)
    q = (
        select(ImageEditDraft.id, ImageEditDraft.revision, ImageEditDraft.updated_at)
        .where(owner.scope(ImageEditDraft), ImageEditDraft.artwork_id == work, ImageEditDraft.base_version_id == base)
        .order_by(ImageEditDraft.updated_at.desc(), ImageEditDraft.id.desc())
        .limit(50)
    )
    return {"items": [dict(r) for r in (await db.execute(q)).mappings()]}


async def create(db: AsyncSession, owner: Owner, work: str, command: NewEdits) -> ImageEditDraft:
    owner.require("edits")
    fingerprint = digest(["new_edits", work, command.model_dump()])
    if old := await owner.replay(db, command.request_id, fingerprint):
        return await get(db, owner, work, old.result["draft_id"])
    await owner.work(db, work, lock=True)
    parent = await owner.version(db, work, command.base_version_id, lock=True)
    if parent.output["kind"] not in {"layers", "flat"}:
        raise ImageGenerationError("invalid_version_file")
    if not command.fork and command.state.tasks[0].version_id != parent.id:
        raise ImageGenerationError("invalid_version_file")
    rows = (await list_drafts(db, owner, work, parent.id))["items"]
    if rows and not command.fork:
        raise changed()
    if len(rows) >= 50:
        raise ImageGenerationError("draft_limit", 409)
    await files(db, owner, work, command.state)
    row = ImageEditDraft(id=uuid4().hex, **owner.keys(), artwork_id=work, base_version_id=parent.id, updated_at=now(), content=command.state.model_dump())
    db.add(row)
    owner.command(db, work, command.request_id, fingerprint, "new_edits", parent=parent.id, result={"draft_id": row.id})
    await db.commit()
    return row


async def save(db: AsyncSession, owner: Owner, work: str, draft_id: str, command: SaveEdits, match: str | None) -> ImageEditDraft:
    row = await get(db, owner, work, draft_id, lock=True)
    check(row, match)
    content = command.state.model_dump()
    if content != row.content:
        await files(db, owner, work, command.state)
        before = {t["id"]: t for t in row.content["tasks"]}
        after = {t["id"]: t for t in content["tasks"]}
        # A task keeps its original version even across retries. Replacing an
        # input is an explicit new task and cannot revive a retired attempt.
        new_ids = after.keys() - before.keys()
        if new_ids and await db.scalar(select(ImageEditItem.id).where(owner.scope(ImageEditItem), ImageEditItem.draft_id == row.id, ImageEditItem.task_id.in_(new_ids)).limit(1)):
            raise changed()
        if any(t["version_id"] != before[key]["version_id"] for key, t in after.items() if key in before):
            raise ImageGenerationError("invalid_version_file")
        for item in (await latest(db, owner, row)).values():
            task = after.get(item.task_id)
            if item.state in OPEN and not task:
                raise ImageGenerationError("artwork_busy", 409)
            if item.state == "accepted" and task and before[item.task_id] != task:
                raise ImageGenerationError("edit_complete", 409)
        row.content = content
        row.revision += 1
        row.offer = {}
        row.updated_at = now()
    await db.commit()
    return row


async def remove(db: AsyncSession, owner: Owner, work: str, draft_id: str, match: str | None) -> None:
    row = await get(db, owner, work, draft_id, lock=True)
    check(row, match)
    if await db.scalar(select(ImageEditItem.id).where(owner.scope(ImageEditItem), ImageEditItem.draft_id == row.id, ImageEditItem.state.in_(ACTIVE))):
        raise ImageGenerationError("artwork_busy", 409)
    await db.delete(row)
    await db.commit()


async def remove_versions(db: AsyncSession, owner: Owner, work: str, ids: list[str]) -> None:
    # Deleting one secondary input never erases other approved branches.
    removed = set(ids)
    for row in await db.scalars(owner.rows(ImageEditDraft).where(ImageEditDraft.artwork_id == work).with_for_update()):
        tasks = [t for t in row.content["tasks"] if t["version_id"] not in removed]
        if not tasks:
            await db.delete(row)
            continue
        if row.base_version_id in removed or tasks != row.content["tasks"]:
            if row.base_version_id in removed:
                row.base_version_id = tasks[0]["version_id"]
            for lost in await db.scalars(owner.rows(ImageEditItem).where(ImageEditItem.draft_id == row.id, ImageEditItem.version_id.in_(ids), ImageEditItem.state != "accepted")):
                lost.state = "removed"
                lost.updated_at = now()
            row.content = {**row.content, "tasks": tasks}
            row.revision += 1
            row.updated_at = now()
            row.offer = {}
        for item in await db.scalars(owner.rows(ImageEditItem).where(ImageEditItem.draft_id == row.id, ImageEditItem.accepted_version_id.in_(ids))):
            item.state = "removed"
            item.accepted_version_id = None
            item.updated_at = now()
