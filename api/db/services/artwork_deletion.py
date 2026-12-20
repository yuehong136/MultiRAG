"""Version tombstones, dependency impact and retriable post-commit private file cleanup."""

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import cast, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import (
    API4Conversation,
    Conversation,
    ImageArtworkCommand,
    ImageBatch,
    ImageEditDraft,
    ImageEditItem,
    ImageFavorite,
    ImageLayoutDraft,
    ImageLayoutTemplate,
    ImageProjectAsset,
    ImageRender,
    ImageVersion,
    ImageVersionRef,
    VideoJob,
    async_db_connection,
)
from api.db.services.artwork_store import Owner, check_revision, digest, now, touch
from api.db.services.edit_drafts import ACTIVE, remove_versions
from api.db.services.image_request import ImageGenerationError
from api.db.services.runtime_attachment_service import RuntimeAttachmentService
from api.media.model_use import active_image_batch

_log = logging.getLogger(__name__)


async def _impact(db: AsyncSession, owner: Owner, artwork_id: str, primary: str | None, version_id: str | None) -> tuple[dict[str, Any], list[str], list[str]]:
    versions = select(ImageVersion.id).where(owner.scope(ImageVersion), ImageVersion.artwork_id == artwork_id, ImageVersion.state == "active")
    if version_id:
        versions = versions.where(ImageVersion.id == version_id)
    ids = list(await db.scalars(versions.order_by(ImageVersion.id)))
    refs = select(ImageVersionRef.file_id).where(owner.scope(ImageVersionRef), ImageVersionRef.version_id.in_(ids)).distinct()
    files = list(await db.scalars(refs))
    works = await db.scalar(
        select(func.count(func.distinct(ImageVersion.artwork_id)))
        .join_from(ImageVersion, ImageVersionRef, ImageVersion.id == ImageVersionRef.version_id)
        .where(owner.scope(ImageVersion), owner.scope(ImageVersionRef), ImageVersion.state == "active", ImageVersion.artwork_id != artwork_id, ImageVersionRef.file_id.in_(files))
    )
    children = await db.scalar(select(func.count()).select_from(ImageVersion).where(owner.scope(ImageVersion), ImageVersion.state == "active", ImageVersion.parent_version_id.in_(ids)))
    shared = select(ImageVersionRef.command_id).where(owner.scope(ImageVersionRef), ImageVersionRef.command_id.is_not(None), ImageVersionRef.source_version_id.in_(ids))
    target = ImageArtworkCommand.artwork_id == artwork_id if not version_id else ImageArtworkCommand.parent_version_id == version_id
    pending = await db.scalar(
        select(func.count()).select_from(ImageArtworkCommand).where(owner.scope(ImageArtworkCommand), ImageArtworkCommand.state == "pending", or_(target, ImageArtworkCommand.id.in_(shared)))
    )
    renders = await db.scalar(select(func.count()).select_from(ImageRender).where(owner.scope(ImageRender), ImageRender.version_id.in_(ids), ImageRender.state.in_(["queued", "running"])))
    active_batches = select(ImageBatch.id).where(owner.scope(ImageBatch), active_image_batch(now()))
    backgrounds = await db.scalar(
        select(func.count())
        .select_from(ImageLayoutDraft)
        .where(owner.scope(ImageLayoutDraft), ImageLayoutDraft.artwork_id == artwork_id, ImageLayoutDraft.base_version_id.in_(ids), ImageLayoutDraft.candidate["batch_id"].astext.in_(active_batches))
    )
    templates = await db.scalar(
        select(func.count()).select_from(ImageLayoutTemplate).where(owner.scope(ImageLayoutTemplate), ImageLayoutTemplate.artwork_id == artwork_id, ImageLayoutTemplate.base_version_id.in_(ids))
    )
    pins = await db.scalar(
        select(func.count())
        .select_from(ImageProjectAsset)
        .where(
            owner.scope(ImageProjectAsset),
            or_(ImageProjectAsset.version_id.in_(ids), ImageProjectAsset.artwork_id == artwork_id) if not version_id else ImageProjectAsset.version_id.in_(ids),
        )
    )
    editing = await db.scalar(
        select(func.count())
        .select_from(ImageEditItem)
        .join(ImageEditDraft, ImageEditDraft.id == ImageEditItem.draft_id)
        .where(
            owner.scope(ImageEditItem),
            owner.scope(ImageEditDraft),
            ImageEditDraft.artwork_id == artwork_id,
            ImageEditItem.state.in_(ACTIVE),
            or_(ImageEditDraft.base_version_id.in_(ids), ImageEditItem.version_id.in_(ids)),
        )
    )
    videos = await db.scalar(
        select(func.count()).select_from(VideoJob).where(VideoJob.tenant_id == owner.tenant_id, VideoJob.owner_id == owner.owner_id, VideoJob.scope == "platform", VideoJob.frame_id.in_(files))
    )
    path = cast("$.** ? (@.id == $ids[*] || @.file_id == $ids[*])", JSONPATH)
    variables = cast({"ids": files}, JSONB)
    chats = await db.scalar(select(func.count()).select_from(Conversation).where(Conversation.user_id == owner.owner_id, func.jsonb_path_exists(Conversation.message, path, variables)))
    agents = await db.scalar(
        select(func.count())
        .select_from(API4Conversation)
        .where(API4Conversation.user_id == owner.owner_id, or_(func.jsonb_path_exists(API4Conversation.message, path, variables), func.jsonb_path_exists(API4Conversation.dsl, path, variables)))
    )
    return (
        {
            **({"templates": templates} if templates else {}),
            **({"project_assets": pins} if pins else {}),
            "related_artworks": works,
            "children": children,
            "chats": (chats or 0) + (agents or 0),
            "videos": videos,
            "pending_tasks": (pending or 0) + (renders or 0) + (backgrounds or 0) + (editing or 0),
            "affects_primary": primary in ids,
            "versions": len(ids),
        },
        ids,
        files,
    )


async def impact(db: AsyncSession, owner: Owner, artwork_id: str, version_id: str | None) -> dict[str, Any]:
    work = await owner.work(db, artwork_id)
    if version_id:
        await owner.version(db, artwork_id, version_id)
    result, _, _ = await _impact(db, owner, artwork_id, work.primary_version_id, version_id)
    return {**result, "revision": work.revision}


async def remove(db: AsyncSession, owner: Owner, artwork_id: str, version_id: str | None, request_id: str, etag: str | None) -> dict[str, Any]:
    owner.require("write")
    fingerprint = digest(["delete", artwork_id, version_id])
    if previous := await owner.replay(db, request_id, fingerprint):
        return {"removed": True, "retained_file_count": previous.result["retained_file_count"]}
    work = await owner.work(db, artwork_id, lock=True)
    check_revision(work, etag)
    if version_id:
        await owner.version(db, artwork_id, version_id, lock=True)
    counts, ids, files = await _impact(db, owner, artwork_id, work.primary_version_id, version_id)
    if counts["affects_primary"]:
        raise ImageGenerationError("primary_in_use", 409)
    if counts.get("project_assets"):
        raise ImageGenerationError("asset_in_use", 409)
    if counts.get("templates"):
        raise ImageGenerationError("template_in_use", 409)
    if counts["pending_tasks"]:
        raise ImageGenerationError("artwork_busy", 409)
    await remove_versions(db, owner, artwork_id, ids)
    await db.execute(delete(ImageLayoutDraft).where(owner.scope(ImageLayoutDraft), ImageLayoutDraft.artwork_id == artwork_id, ImageLayoutDraft.base_version_id.in_(ids)))
    for model in (ImageFavorite, ImageRender, ImageVersionRef):
        await db.execute(delete(model).where(owner.scope(model), model.version_id.in_(ids)))
    await db.execute(update(ImageVersion).where(owner.scope(ImageVersion), ImageVersion.id.in_(ids)).values(state="removed", output={}))
    # Preserve request keys and structural edges, never restore deleted paid output.
    commands = owner.rows(ImageArtworkCommand).where(ImageArtworkCommand.artwork_id == artwork_id, ImageArtworkCommand.operation != "delete")
    for command in await db.scalars(commands):
        published = command.result.get("version_ids", [])
        if (
            not version_id
            or command.result.get("version_id") == version_id
            or version_id in published
            or (command.operation in {"render", "patch", "draft", "new_template"} and command.parent_version_id == version_id)
        ):
            command.state, command.result = "removed", {}
    touch(work)
    if not version_id:
        work.title, work.state = "", "removed"
    await db.flush()
    candidates = await RuntimeAttachmentService.unreferenced(db, owner.owner_id, files)
    result = {"removed": True, "retained_file_count": len(files) - len(candidates)}
    command = owner.command(db, artwork_id, request_id, fingerprint, "delete", parent=version_id, state="cleanup" if candidates else "ready", result={**result, "candidates": candidates})
    await db.commit()
    if candidates:
        await cleanup(owner, command.id)
    return result


async def cleanup(owner: Owner, command_id: str) -> None:
    async with async_db_connection() as db:
        await owner.lock(db)
        command = await db.scalar(owner.rows(ImageArtworkCommand).where(ImageArtworkCommand.id == command_id, ImageArtworkCommand.state == "cleanup").with_for_update())
        if not command:
            return
        command.updated_at = now()
        try:
            await RuntimeAttachmentService.remove_unreferenced(db, owner.owner_id, command.result["candidates"])
        except Exception as exc:
            _log.warning("Private artwork cleanup deferred error=%s", type(exc).__name__)
        else:
            command.result = {"removed": True, "retained_file_count": command.result["retained_file_count"]}
            command.state = "ready"
        await db.commit()


async def retry_cleanup() -> None:
    async with async_db_connection() as db:
        jobs = (
            await db.execute(
                select(ImageArtworkCommand.tenant_id, ImageArtworkCommand.owner_id, ImageArtworkCommand.id)
                .where(ImageArtworkCommand.state == "cleanup", ImageArtworkCommand.updated_at < now() - timedelta(seconds=15))
                .order_by(ImageArtworkCommand.updated_at)
                .limit(4)
            )
        ).all()
    for tenant_id, owner_id, command_id in jobs:
        await cleanup(Owner(tenant_id, owner_id), command_id)
