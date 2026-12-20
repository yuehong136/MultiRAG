"""Durable, leased CPU jobs. A retry can never invoke the image provider."""

import asyncio
import logging
import math
from datetime import timedelta
from functools import partial
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from api.db.db_models import ImageRender, ImageVersion, ImageVersionRef, async_db_connection
from api.db.services.artwork_store import Owner, digest, enabled, enabled_tenants, missing, now
from api.db.services.file_service import FileService, RuntimeAttachmentError
from api.db.services.image_assets import store_runtime_image
from api.db.services.image_request import ImageGenerationError
from api.media.artwork_pixels import MAX_BYTES, RENDERER, PixelError, caption_image, composite, decode, png, render
from api.media.artwork_protocol import LayerPreview, Layers
from common.asyncio_utils import LoopLocalSemaphore, finish_owned_work

_capacity = LoopLocalSemaphore(2)
_log = logging.getLogger(__name__)


def _load(owner: Owner, file_id: str) -> tuple[bytes, str]:
    descriptor = FileService.resolve_runtime_upload(owner.owner_id, file_id)
    if (descriptor.get("origin") or {}).get("artwork_tenant_id", owner.tenant_id) != owner.tenant_id:
        raise PixelError("source_unavailable")
    if descriptor["size"] > MAX_BYTES:
        raise PixelError("over_budget")
    data = FileService.get_blob(owner.owner_id, file_id)
    if not data or len(data) != descriptor["size"]:
        raise PixelError("source_unavailable")
    return data, descriptor["mime_type"]


async def layer_preview(db: AsyncSession, owner: Owner, work: str, version: str, layer_id: str, body: LayerPreview) -> bytes:
    owner.require("render")
    row = await owner.version(db, work, version)
    if row.output["kind"] != "layers":
        raise missing()
    manifest = Layers.model_validate(row.output)
    layer = next((item for item in manifest.layers if item.layer_id == layer_id), None)
    if layer is None or (not layer.z_index and body.text):
        raise missing()
    await db.commit()

    def preview() -> bytes:
        if layer is None:
            raise missing()
        left, top, right, bottom = layer.bounds
        limit = min(1440, math.isqrt(20_000_000 // len(manifest.layers)))
        with caption_image(body.text, right - left, bottom - top) if body.text else decode(*_load(owner, layer.source_file_id), (layer.source_width, layer.source_height)) as image:
            image.thumbnail((limit, limit))
            return png(image)

    try:
        async with _capacity:
            return await finish_owned_work(asyncio.to_thread(preview))
    except PixelError as exc:
        raise ImageGenerationError(str(exc)) from None
    except RuntimeAttachmentError:
        raise missing() from None


async def verify_sources(owner: Owner, output: dict[str, Any]) -> None:
    def verify() -> None:
        load = partial(_load, owner)
        if output["kind"] == "flat":
            decode(*load(output["file_id"])).close()
        elif output["kind"] == "layers":
            composite(Layers.model_validate(output), load, "validate")
        else:
            for file_id in output["file_ids"]:
                FileService.resolve_runtime_upload(owner.owner_id, file_id)

    try:
        async with _capacity:
            await finish_owned_work(asyncio.to_thread(verify))
    except PixelError as exc:
        raise ImageGenerationError(str(exc)) from None
    except RuntimeAttachmentError:
        raise ImageGenerationError("source_unavailable", 404) from None


def info(row: ImageRender) -> dict[str, Any]:
    return {"id": row.id, "state": row.state, "purpose": row.purpose, "file_id": row.file_id if row.state == "ready" else None, "width": row.width, "height": row.height, "error_code": row.error_code}


async def get_render(db: AsyncSession, owner: Owner, artwork_id: str, render_id: str) -> ImageRender:
    row = await db.scalar(
        owner.rows(ImageRender)
        .join(ImageVersion, ImageVersion.id == ImageRender.version_id)
        .where(owner.scope(ImageVersion), ImageRender.id == render_id, ImageVersion.artwork_id == artwork_id, ImageVersion.state == "active")
    )
    if not row:
        raise missing()
    return row


async def queue_render(db: AsyncSession, owner: Owner, artwork_id: str, version_id: str, request_id: str, purpose: str) -> ImageRender:
    owner.require("render")
    fingerprint = digest(["render", artwork_id, version_id, purpose, "png"])
    if previous := await owner.replay(db, request_id, fingerprint):
        return await get_render(db, owner, artwork_id, previous.result["render_id"])
    await owner.work(db, artwork_id, lock=True)
    version = await owner.version(db, artwork_id, version_id, lock=True)
    if version.output["kind"] == "files":
        raise ImageGenerationError("files_only", 409)
    row = await db.scalar(
        owner.rows(ImageRender)
        .where(ImageRender.version_id == version.id, ImageRender.purpose == purpose, ImageRender.renderer_version == RENDERER, ImageRender.spec_digest == digest(version.output))
        .with_for_update()
    )
    if not row:
        row = owner.enqueue(db, version, purpose)
    elif row.state == "failed":
        row.updated_at, row.state, row.error_code = now(), "queued", None
    owner.command(db, artwork_id, request_id, fingerprint, "render", parent=version_id, result={"render_id": row.id})
    await db.commit()
    return row


def _due() -> ColumnElement[bool]:
    return or_(ImageRender.state == "queued", and_(ImageRender.state == "running", ImageRender.updated_at < now() - timedelta(minutes=3)))


async def _claim(render_id: str) -> tuple[ImageRender, ImageVersion] | None:
    async with async_db_connection() as db:
        row = await db.scalar(update(ImageRender).where(ImageRender.id == render_id, ImageRender.renderer_version == RENDERER, _due()).values(updated_at=now(), state="running").returning(ImageRender))
        if not row or not enabled(row.tenant_id, "render"):
            return None
        owner = Owner(row.tenant_id, row.owner_id)
        version = await db.scalar(owner.rows(ImageVersion).where(ImageVersion.id == row.version_id, ImageVersion.state == "active"))
        if not version:
            return None
        await db.commit()
        return row, version


async def _publish(job: ImageRender, version: ImageVersion, owner: Owner, result: tuple[str, int, int] | None, error: str | None) -> bool:
    async with async_db_connection() as db:
        await owner.lock(db)
        await owner.work(db, version.artwork_id, lock=True)
        await owner.version(db, version.artwork_id, version.id, lock=True)
        current = await db.scalar(owner.rows(ImageRender).where(ImageRender.id == job.id, ImageRender.state == "running", ImageRender.updated_at == job.updated_at).with_for_update())
        if not current:
            return False
        current.updated_at = now()
        if result:
            current.file_id, current.width, current.height = result
            ordinal = await db.scalar(
                select(func.count()).select_from(ImageVersionRef).where(owner.scope(ImageVersionRef), ImageVersionRef.version_id == version.id, ImageVersionRef.role == job.purpose)
            )
            owner.ref(db, job.purpose, result[0], ordinal or 0, version=version.id)
            current.state = "ready"
        else:
            current.state, current.error_code = "failed", error
        await db.commit()
        return True


async def _run(job: ImageRender, version: ImageVersion) -> None:
    owner = Owner(job.tenant_id, job.owner_id)
    try:
        data, width, height = await asyncio.to_thread(render, version.output, partial(_load, owner), job.purpose)
        file = await asyncio.to_thread(store_runtime_image, owner.owner_id, data, "image/png", job.purpose, {"artwork_tenant_id": owner.tenant_id, "artwork_purpose": job.purpose})
    except Exception as exc:
        code = str(exc) if isinstance(exc, PixelError) else "render_failed"
        _log.warning("Image render failed purpose=%s error=%s", job.purpose, type(exc).__name__)
        await _publish(job, version, owner, None, code)
        return
    keep = False
    try:
        keep = await _publish(job, version, owner, (file["id"], width, height), None)
    except Exception:
        keep = True
        # Resolve a lost commit acknowledgement before discarding any private bytes.
        async with async_db_connection() as db:
            keep = bool(await db.scalar(select(ImageRender.id).where(ImageRender.id == job.id, ImageRender.file_id == file["id"])))
        raise
    finally:
        if not keep:
            await asyncio.to_thread(FileService.remove_runtime_uploads, owner.owner_id, [file["id"]])


async def process_render(render_id: str) -> None:
    async with _capacity:
        if claimed := await _claim(render_id):
            await finish_owned_work(_run(*claimed))


async def render_due() -> None:
    tenants = enabled_tenants("render")
    if tenants is not None and not tenants:
        return
    async with async_db_connection() as db:
        query = select(ImageRender.id).where(_due(), ImageRender.renderer_version == RENDERER)
        # A paused tenant must never block recovery for the other tenants.
        if tenants is not None:
            query = query.where(ImageRender.tenant_id.in_(tenants))
        ids = list(await db.scalars(query.order_by(ImageRender.updated_at, ImageRender.id).limit(2)))
    async with asyncio.TaskGroup() as group:
        for rid in ids:
            group.create_task(process_render(rid))


async def thumbnails(owner: Owner, version_ids: list[str]) -> None:
    if not enabled(owner.tenant_id, "render") or not version_ids:
        return
    async with async_db_connection() as db:
        ids = list(await db.scalars(select(ImageRender.id).where(owner.scope(ImageRender), ImageRender.version_id.in_(version_ids), ImageRender.purpose == "thumbnail", _due())))
    for rid in ids:
        await process_render(rid)
