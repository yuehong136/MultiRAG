"""Private, opt-in Ark transcription. No provider styles, markup or raw responses."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import ImageArtworkCommand, ImageBatch, ImageVersion, ImageVersionRef
from api.db.services.artwork_store import Owner, enabled, missing
from common.image_providers import GeneratedImage


def _plain(raw: Any) -> str | None:
    if not isinstance(raw, str) or not 0 < len(raw) <= 4096:
        return None
    text = raw.replace("\r\n", "\n").strip()
    if not text or any(not c.isprintable() and c != "\n" for c in text):
        return None
    if any(tag in text.casefold() for tag in ("<", ">", "://", "data:", "javascript:")):
        return None
    return text


def collect(batch: ImageBatch, images: list[dict[str, Any]], outputs: list[GeneratedImage]) -> dict[str, str]:
    options = batch.params.get("layer_decomposition_options")
    if not (
        batch.source == "studio"
        and batch.saved
        and batch.provider == "VolcEngine"
        and batch.params.get("layer_decomposition") is True
        and isinstance(options, dict)
        and options.get("text_recognition") is True
        and 2 <= len(images) == len(outputs) <= 100
        and all(item.get("layer") for item in images)
        and enabled(batch.tenant_id, "render")
    ):
        return {}
    hints: dict[str, str] = {}
    available = 16384
    for item, output in zip(images, outputs, strict=True):
        if not item["layer"]["z_index"]:
            continue
        ocr = output.details.get("text_recognition")
        value = _plain(ocr.get("text")) if isinstance(ocr, dict) else None
        if value and len(value) <= available:
            hints[item["id"]] = value
            available -= len(value)
    return hints


async def read(db: AsyncSession, owner: Owner, work: str, version: str, layer_id: str) -> dict[str, str | None]:
    owner.require("render")
    row = await owner.version(db, work, version)
    layer = next((item for item in row.output.get("layers", []) if item["layer_id"] == layer_id and item["z_index"]), None)
    if layer is None:
        raise missing()
    file_id = layer["source_file_id"]
    # Compositions share immutable source files. Read only the matching
    # split in this work and only while both its batch and version are live.
    text = await db.scalar(
        select(ImageArtworkCommand.result["suggestions"][file_id].astext)
        .select_from(ImageArtworkCommand)
        .join(ImageBatch, ImageBatch.id == ImageArtworkCommand.batch_id)
        .join(ImageVersion, ImageVersion.batch_id == ImageBatch.id)
        .join(ImageVersionRef, ImageVersionRef.version_id == ImageVersion.id)
        .where(
            owner.scope(ImageArtworkCommand),
            owner.scope(ImageBatch),
            owner.scope(ImageVersion),
            owner.scope(ImageVersionRef),
            ImageArtworkCommand.artwork_id == work,
            ImageArtworkCommand.operation == "split",
            ImageArtworkCommand.state == "ready",
            ImageBatch.state == "succeeded",
            ImageBatch.saved.is_(True),
            ImageVersion.artwork_id == work,
            ImageVersion.operation == "split",
            ImageVersion.state == "active",
            ImageVersionRef.role == "source",
            ImageVersionRef.file_id == file_id,
        )
    )
    return {"text": _plain(text)}
