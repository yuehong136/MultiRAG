"""Non-billable commands. Re-check immutable inputs after releasing a transaction for file IO."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import ImageArtwork, ImageArtworkCommand, ImageBatch, ImageFavorite, ImageVersion
from api.db.services.artwork_renders import verify_sources
from api.db.services.artwork_store import Owner, check_revision, conflict, digest, missing, published_file, touch, version_body
from api.db.services.image_request import ImageGenerationError
from api.media.artwork_protocol import Compose, Import, Layers, Patch, split_output


async def _source_batch(db: AsyncSession, owner: Owner, body: Import, *, lock: bool = False) -> ImageBatch:
    query = select(ImageBatch).where(owner.scope(ImageBatch), ImageBatch.id == body.batch_id, ImageBatch.state != "removed")
    batch = await db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)
    if not batch:
        raise missing()
    if await db.scalar(
        select(ImageArtworkCommand.id).where(owner.scope(ImageArtworkCommand), ImageArtworkCommand.batch_id == batch.id, ImageArtworkCommand.operation.in_(["background", "edit_item"]))
    ):
        raise ImageGenerationError("candidate_unavailable", 409)
    if not batch.saved or batch.state != "succeeded":
        raise ImageGenerationError("save_batch_first", 409)
    if body.output_index >= len(batch.images) or (body.output_index and batch.params.get("layer_decomposition")):
        raise ImageGenerationError("output_index")
    return batch


async def _import_output(owner: Owner, batch: ImageBatch, index: int) -> dict[str, Any]:
    output = split_output(batch.images) if batch.params.get("layer_decomposition") else {"kind": "flat", "file_id": batch.images[index]["id"]}
    try:
        await verify_sources(owner, output)
    except ImageGenerationError as exc:
        if output["kind"] != "layers" or exc.code not in {"invalid_geometry", "over_budget", "unsupported_format"}:
            raise
        output = {"kind": "files", "file_ids": [item["id"] for item in batch.images], "reason": exc.code}
        await verify_sources(owner, output)
    return output


async def import_batch(db: AsyncSession, owner: Owner, body: Import) -> dict[str, Any]:
    owner.require("write")
    fingerprint = digest(["import", body.batch_id, body.output_index])
    if previous := await owner.replay(db, body.request_id, fingerprint, lock=False):
        return previous.result
    source = await _source_batch(db, owner, body)
    snapshot = digest(source.images)
    await db.commit()
    output = await _import_output(owner, source, body.output_index)
    if previous := await owner.replay(db, body.request_id, fingerprint):
        return previous.result
    mapped = list(await db.scalars(owner.rows(ImageVersion).where(ImageVersion.batch_id == body.batch_id)))
    work = await owner.work(db, mapped[0].artwork_id, lock=True) if mapped else None
    batch = await _source_batch(db, owner, body, lock=True)
    if digest(batch.images) != snapshot or await db.scalar(
        select(ImageArtworkCommand.id).where(owner.scope(ImageArtworkCommand), ImageArtworkCommand.batch_id == batch.id, ImageArtworkCommand.state == "pending")
    ):
        raise ImageGenerationError("artwork_busy", 409)
    existing = next((v for v in mapped if v.output_index == body.output_index), None)
    if existing and existing.state != "active":
        raise conflict()
    if work is None:
        work = await owner.create_work(db)
    if not existing:
        existing = await owner.append(db, work, "import", output, batch_id=batch.id, index=body.output_index)
        touch(work)
    result = {"artwork_id": work.id, "version_id": existing.id}
    owner.command(db, work.id, body.request_id, fingerprint, "import", batch_id=batch.id, result=result)
    await db.commit()
    return result


async def compose(db: AsyncSession, owner: Owner, artwork_id: str, body: Compose) -> dict[str, Any]:
    owner.require("render")
    output = body.output.model_dump(exclude_none=True)
    fingerprint = digest(["compose", artwork_id, body.parent_version_id, output])

    async def replay(row: ImageArtworkCommand) -> dict[str, Any]:
        version = await owner.version(db, artwork_id, row.result["version_id"])
        return await version_body(db, owner, version)

    if previous := await owner.replay(db, body.request_id, fingerprint, lock=False):
        return await replay(previous)
    parent = await owner.version(db, artwork_id, body.parent_version_id)
    if parent.output["kind"] != "layers" or not body.output.preserves(Layers.model_validate(parent.output)):
        raise ImageGenerationError("immutable_layer_source")
    # Keep the original source order for stable layer labels across branches.
    # Request normalization and painting still use z_index exclusively.
    by_id = {item["layer_id"]: item for item in output["layers"]}
    output["layers"] = [by_id[item["layer_id"]] for item in parent.output["layers"]]
    await db.commit()
    await verify_sources(owner, output)
    if previous := await owner.replay(db, body.request_id, fingerprint):
        return await replay(previous)
    work = await owner.work(db, artwork_id, lock=True)
    await owner.version(db, artwork_id, body.parent_version_id, lock=True)
    child = await owner.append(db, work, "compose", output, parent=body.parent_version_id)
    owner.command(db, artwork_id, body.request_id, fingerprint, "compose", parent=body.parent_version_id, result={"version_id": child.id})
    touch(work)
    await db.commit()
    return await version_body(db, owner, child)


async def patch(db: AsyncSession, owner: Owner, artwork_id: str, body: Patch, etag: str | None) -> ImageArtwork:
    owner.require("write")
    fingerprint = digest(["patch", artwork_id, body.model_dump(exclude_unset=True)])
    if await owner.replay(db, body.request_id, fingerprint):
        return await owner.work(db, artwork_id)
    work = await owner.work(db, artwork_id, lock=True)
    check_revision(work, etag)
    if "primary_version_id" in body.model_fields_set:
        if body.primary_version_id:
            version = await owner.version(db, artwork_id, body.primary_version_id, lock=True)
            if not await published_file(db, owner, version):
                raise ImageGenerationError("export_required", 409)
        work.primary_version_id = body.primary_version_id
    if body.title is not None:
        work.title = body.title
    owner.command(db, artwork_id, body.request_id, fingerprint, "patch", parent=body.primary_version_id)
    touch(work)
    await db.commit()
    return work


async def favorite(db: AsyncSession, owner: Owner, artwork_id: str, version_id: str, wanted: bool) -> dict[str, Any]:
    owner.require("write")
    await owner.lock(db)
    work = await owner.work(db, artwork_id, lock=True)
    await owner.version(db, artwork_id, version_id, lock=True)
    current = await db.scalar(owner.rows(ImageFavorite).where(ImageFavorite.version_id == version_id))
    if bool(current) != wanted:
        if current:
            await db.delete(current)
        else:
            db.add(ImageFavorite(**owner.keys(), version_id=version_id))
        touch(work)
    await db.commit()
    return {"favorite": wanted, "revision": work.revision}
