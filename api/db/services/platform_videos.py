"""Per-user video authority and always-fresh tenant credentials."""

import asyncio
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.db import db_models
from api.db.db_models import VideoJob
from api.db.services.file_service import FileService, RuntimeAttachmentError
from api.db.services.model_provider_service import resolve_config
from api.db.services.runtime_attachment_service import RuntimeAttachmentService
from api.media.video_frames import video_frame
from api.media.video_jobs import VideoJobs
from common.video_protocol import MAX_FRAME_BYTES, FirstFrame, VideoError, VideoTarget


async def platform_target(db: AsyncSession, tenant_id: str, model_id: str) -> VideoTarget:
    try:
        config = await resolve_config(db, tenant_id, model_id, "video_generation")
    except (ValueError, LookupError):
        raise VideoError("video_model_unavailable", 404) from None
    return VideoTarget(config["llm_factory"], config["llm_name"], config.get("api_key_payload", config["api_key"]), config.get("api_base") or "")


async def _resolve(job: VideoJob) -> VideoTarget:
    async with db_models.async_db_connection() as db:
        return await platform_target(db, job.tenant_id, job.model_id)


async def _hold(db: AsyncSession, owner_id: str, file_id: str) -> None:
    await RuntimeAttachmentService.lock_owner(db, owner_id)
    try:
        await FileService.resolve_runtime_uploads(owner_id, [file_id])
    except RuntimeAttachmentError:
        raise VideoError("invalid_video_frame") from None


async def _release(db: AsyncSession, owner_id: str, file_id: str) -> None:
    await RuntimeAttachmentService.lock_owner(db, owner_id)
    await RuntimeAttachmentService.remove_unreferenced(db, owner_id, [file_id])


def platform_jobs() -> VideoJobs:
    if db_models.async_session_factory is None:
        raise VideoError("video_storage_unavailable", 503)
    return VideoJobs(db_models.async_session_factory, "platform", _resolve, hold_frame=_hold, release_frame=_release)


async def first_frame(owner_id: str, file_id: str | None) -> FirstFrame | None:
    if not file_id:
        return None
    try:
        descriptors: list[dict[str, Any]] = await FileService.resolve_runtime_uploads(owner_id, [file_id])
        if not descriptors or int(descriptors[0].get("size", 0)) > MAX_FRAME_BYTES:
            raise VideoError("video_frame_too_large", 413)
        data = await asyncio.to_thread(FileService.get_blob, owner_id, file_id)
        if not data:
            raise VideoError("invalid_video_frame")
        return await asyncio.to_thread(video_frame, data)
    except RuntimeAttachmentError:
        raise VideoError("invalid_video_frame") from None
