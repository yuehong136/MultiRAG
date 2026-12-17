"""Runtime image inputs and outputs shared by the editor, chats and Agent tools."""

import asyncio
from typing import Any

from api.db.services.file_service import FileService, RuntimeAttachmentError
from common.image_providers import ImageRequestError
from common.image_selection import checked_mask
from core.llm.image_generation import InputImage, image_mime_type

EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
_MAX_INPUT_BYTES = 128 * 1024 * 1024


def runtime_image_url(file_id: str) -> str:
    return f"/api/v1/documents/runtime/{file_id}/image"


def store_runtime_image(owner_id: str, data: bytes, mime_type: str, stem: str = "image", origin: dict[str, Any] | None = None) -> dict[str, Any]:
    name = f"{stem}.{EXTENSIONS[mime_type]}"
    descriptor = FileService.store_runtime_file(owner_id, name, data, mime_type, origin)
    return {"id": descriptor["id"], "name": name, "url": runtime_image_url(descriptor["id"]), "mime_type": mime_type, "size": len(data)}


async def input_images(owner_id: str, file_ids: list[str]) -> list[InputImage]:
    """Resolve ordered owner-scoped references. Never accept caller-provided names, URLs or buckets."""
    if not file_ids:
        return []
    try:
        files = await FileService.resolve_runtime_uploads(owner_id, file_ids)
    except RuntimeAttachmentError:
        raise RuntimeAttachmentError("An image in image_ids does not exist or does not belong to this user.") from None
    if sum(int(file.get("size", 0)) for file in files) > _MAX_INPUT_BYTES:
        raise RuntimeAttachmentError("The reference images are too large.")
    images: list[InputImage] = []
    remaining = _MAX_INPUT_BYTES
    for file in files:
        data = await asyncio.to_thread(FileService.get_blob, owner_id, file["id"])
        mime_type = image_mime_type(data or b"")
        if mime_type is None:
            raise RuntimeAttachmentError("A reference is not a PNG, JPEG or WebP image.")
        remaining -= len(data)
        if remaining < 0:
            raise RuntimeAttachmentError("The reference images are too large.")
        images.append(InputImage(data, mime_type, file["name"]))
    return images


def _checked_mask(base: InputImage, mask: InputImage, encoding: str) -> tuple[InputImage, tuple[str, bytes, str]]:
    try:
        return checked_mask(base, mask, encoding)
    except ImageRequestError as exc:
        raise RuntimeAttachmentError(str(exc)) from exc


async def selection(owner_id: str, images: list[InputImage], file_id: str, encoding: str | None) -> tuple[str, bytes, str]:
    """Validate and bind a selection to the first image. The mask never enters the reference list."""
    if not images or not encoding:
        raise RuntimeAttachmentError("A selection requires a supported model and reference image.")
    (mask,) = await input_images(owner_id, [file_id])
    images[0], part = await asyncio.to_thread(_checked_mask, images[0], mask, encoding)
    return part
