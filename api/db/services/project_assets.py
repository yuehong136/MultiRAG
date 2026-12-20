"""Pinned versions for one owner and destination artwork. Pins never follow a cover change."""

import asyncio
import hashlib
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from api.db.db_models import ImageArtwork, ImageProjectAsset, ImageRender, ImageSeries, ImageVersion
from api.db.services.artwork_queries import version_file
from api.db.services.artwork_renders import _capacity, _load
from api.db.services.artwork_store import Owner, digest, missing, now, touch
from api.db.services.file_service import RuntimeAttachmentError
from api.db.services.image_request import ImageGenerationError
from api.media.artwork_pixels import RENDERER, PixelError, decode
from api.media.series_protocol import AddAsset, DataRow, Sheet
from common.asyncio_utils import finish_owned_work


@dataclass(frozen=True, slots=True)
class Pin:
    id: str
    version_id: str
    layer_id: str | None
    role: str
    file_id: str
    spec: str
    signature: str

    def sign(self, raw: bytes) -> str:
        return digest([self.version_id, self.layer_id, self.role, self.file_id, self.spec, hashlib.sha256(raw).hexdigest()])

    def verify(self, raw: bytes) -> None:
        if self.sign(raw) != self.signature:
            raise PixelError("asset_changed")


async def _file(db: AsyncSession, owner: Owner, version: ImageVersion, layer_id: str | None) -> str:
    output = version.output
    if layer_id:
        for item in output.get("layers", []):
            if item["layer_id"] == layer_id and item["mode"] == "raster" and item["visible"] and item["opacity"]:
                return str(item["source_file_id"])
        raise missing()
    if output["kind"] == "flat":
        return str(output["file_id"])
    if output["kind"] == "layers":
        file_id = await db.scalar(
            select(ImageRender.file_id).where(
                owner.scope(ImageRender),
                ImageRender.version_id == version.id,
                ImageRender.purpose == "export",
                ImageRender.state == "ready",
                ImageRender.spec_digest == digest(output),
                ImageRender.renderer_version == RENDERER,
            )
        )
        if file_id:
            return file_id
    raise ImageGenerationError("export_required", 409)


async def _version(db: AsyncSession, owner: Owner, key: str) -> ImageVersion:
    item = await db.scalar(owner.rows(ImageVersion).where(ImageVersion.id == key, ImageVersion.state == "active").execution_options(populate_existing=True))
    if not item:
        raise missing()
    return item


def _check_file(owner: Owner, pin: Pin) -> str:
    try:
        data, mime = _load(owner, pin.file_id)
        decode(data, mime).close()
        return pin.sign(data)
    except (PixelError, RuntimeAttachmentError):
        raise ImageGenerationError("source_unavailable", 409) from None


async def _summaries(db: AsyncSession, owner: Owner, work: str, key: str | None = None) -> list[dict[str, Any]]:
    # Use the same stable numbering as the version strip, including tombstones.
    prior = aliased(ImageVersion)
    number = (
        select(func.count())
        .select_from(prior)
        .where(owner.scope(prior), prior.artwork_id == ImageVersion.artwork_id, tuple_(prior.created_at, prior.id) <= tuple_(ImageVersion.created_at, ImageVersion.id))
        .correlate(ImageVersion)
        .scalar_subquery()
    )
    query = (
        select(
            ImageProjectAsset.id,
            ImageVersion.artwork_id,
            ImageArtwork.title,
            ImageProjectAsset.version_id,
            number.label("number"),
            version_file(owner, "thumbnail").label("thumbnail_file_id"),
            ImageProjectAsset.layer_id,
            ImageProjectAsset.role,
            ImageProjectAsset.digest,
        )
        .select_from(ImageProjectAsset)
        .join(ImageVersion, ImageProjectAsset.version_id == ImageVersion.id)
        .join(ImageArtwork, ImageVersion.artwork_id == ImageArtwork.id)
        .where(
            owner.scope(ImageProjectAsset), owner.scope(ImageVersion), owner.scope(ImageArtwork), ImageArtwork.state == "active", ImageVersion.state == "active", ImageProjectAsset.artwork_id == work
        )
        .order_by(ImageProjectAsset.created_at.desc(), ImageProjectAsset.id)
    )
    if key:
        query = query.where(ImageProjectAsset.id == key)
    return [dict(row) for row in (await db.execute(query.limit(50))).mappings()]


async def _summary(db: AsyncSession, owner: Owner, work: str, key: str) -> dict[str, Any]:
    rows = await _summaries(db, owner, work, key)
    if not rows:
        raise missing()
    return rows[0]


async def list_assets(db: AsyncSession, owner: Owner, work: str) -> dict[str, Any]:
    owner.require("project_assets")
    await owner.work(db, work)
    return {"items": await _summaries(db, owner, work)}


async def _find(db: AsyncSession, owner: Owner, work: str, key: str) -> ImageProjectAsset:
    result = await db.scalar(owner.rows(ImageProjectAsset).where(ImageProjectAsset.artwork_id == work, ImageProjectAsset.id == key))
    if not result:
        raise missing()
    return result


async def pin(db: AsyncSession, owner: Owner, work: str, command: AddAsset) -> dict[str, Any]:
    owner.require("project_assets")
    mark = digest(["pin_asset", work, command.model_dump()])
    await owner.work(db, work)
    await owner.work(db, command.artwork_id)
    version = await owner.version(db, command.artwork_id, command.version_id)
    file_id = await _file(db, owner, version, command.layer_id)
    candidate = Pin(uuid4().hex, version.id, command.layer_id, command.role, file_id, digest(version.output), "")
    await db.commit()
    async with _capacity:
        signature = await finish_owned_work(asyncio.to_thread(_check_file, owner, candidate))
    owner.require("project_assets")
    if previous := await owner.replay(db, command.request_id, mark):
        return await _summary(db, owner, work, previous.result["asset_id"])
    artwork = await owner.work(db, work, lock=True)
    current = await owner.version(db, command.artwork_id, command.version_id, lock=True)
    if digest(current.output) != candidate.spec or await _file(db, owner, current, command.layer_id) != file_id:
        raise ImageGenerationError("asset_changed", 409)
    pins = list(await db.scalars(owner.rows(ImageProjectAsset).where(ImageProjectAsset.artwork_id == work)))
    match = next((p for p in pins if p.digest == signature), None)
    if not match:
        if len(pins) >= 50:
            raise ImageGenerationError("asset_limit", 409)
        match = ImageProjectAsset(**owner.keys(), id=candidate.id, artwork_id=work, version_id=current.id, layer_id=candidate.layer_id, role=candidate.role, digest=signature, created_at=now())
        db.add(match)
        touch(artwork)
    owner.command(db, work, command.request_id, mark, "pin_asset", result={"asset_id": match.id})
    await db.commit()
    return await _summary(db, owner, work, match.id)


async def remove(db: AsyncSession, owner: Owner, work: str, key: str, request_id: str) -> None:
    owner.require("project_assets")
    mark = digest(["unpin_asset", work, key])
    if await owner.replay(db, request_id, mark):
        return
    artwork = await owner.work(db, work, lock=True)
    pin = await _find(db, owner, work, key)
    sheets = await db.scalars(select(ImageSeries.content).where(owner.scope(ImageSeries), ImageSeries.artwork_id == work))
    if any(key in row.assets() for sheet in sheets for row in Sheet.model_validate(sheet).rows):
        raise ImageGenerationError("asset_in_use", 409)
    await db.delete(pin)
    touch(artwork)
    owner.command(db, work, request_id, mark, "unpin_asset")
    await db.commit()


async def resolve(db: AsyncSession, owner: Owner, work: str, rows: list[DataRow]) -> dict[str, Pin]:
    """Bind only project entries explicitly selected by this sheet, never IDs from the CSV."""
    requested: dict[str, set[str]] = {}
    for row in rows:
        if row.background_id:
            if row.background_id in requested and requested[row.background_id] != {"background"}:
                raise ImageGenerationError("invalid_asset")
            requested[row.background_id] = {"background"}
        for product in row.products.values():
            if product in requested and requested[product] == {"background"}:
                raise ImageGenerationError("invalid_asset")
            requested[product] = {"product", "original"}
    if not requested:
        return {}
    owner.require("project_assets")
    query = owner.rows(ImageProjectAsset).where(ImageProjectAsset.artwork_id == work, ImageProjectAsset.id.in_(requested))
    pins = {}
    for item in await db.scalars(query):
        if item.role not in requested[item.id]:
            raise ImageGenerationError("invalid_asset")
        version = await _version(db, owner, item.version_id)
        await owner.work(db, version.artwork_id)
        file_id = await _file(db, owner, version, item.layer_id)
        pins[item.id] = Pin(item.id, version.id, item.layer_id, item.role, file_id, digest(version.output), item.digest)
    if pins.keys() != requested.keys():
        raise missing()
    return pins
