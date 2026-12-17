"""Runtime image inputs and outputs shared by the editor, chats and Agent tools."""

import asyncio
from io import BytesIO
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

from api.db.services.file_service import FileService, RuntimeAttachmentError
from core.llm.image_generation import InputImage, image_mime_type

EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
_MAX_INPUT_BYTES = 128 * 1024 * 1024
_MAX_PIXELS = 8192 * 8192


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
    """The Web editor sends transparent pixels for the area to edit in display orientation."""
    if mask.mime_type != "image/png" or len(mask.data) >= 4_000_000:
        raise RuntimeAttachmentError("The selection must be a PNG smaller than 4 MB.")
    try:
        with Image.open(BytesIO(base.data)) as source, Image.open(BytesIO(mask.data)) as overlay:
            if any(image.width * image.height > _MAX_PIXELS or getattr(image, "is_animated", False) for image in (source, overlay)):
                raise RuntimeAttachmentError("Unsupported image dimensions or animation.")
            if overlay.format != "PNG" or "A" not in overlay.getbands():
                raise RuntimeAttachmentError("A selection requires a PNG alpha channel.")
            normalized = ImageOps.exif_transpose(source)
            if overlay.size != normalized.size:
                raise RuntimeAttachmentError("The selection must match the first image.")
            alpha = overlay.getchannel("A")
            if alpha.getextrema()[0] != 0:
                raise RuntimeAttachmentError("The selection is empty.")
            if source.format != "PNG" or source.getexif().get(274, 1) != 1:
                buf = BytesIO()
                normalized.convert("RGBA").save(buf, format="PNG")
                if buf.tell() >= 50_000_000:
                    raise RuntimeAttachmentError("The normalized image is too large.")
                base = InputImage(buf.getvalue(), "image/png", "base.png")
            if encoding == "alpha":
                data = mask.data
            elif encoding in ("binary", "grayscale"):
                selection = ImageOps.invert(alpha)
                if encoding == "binary":
                    selection = selection.point([0] * 128 + [255] * 128)
                buf = BytesIO()
                selection.save(buf, format="PNG")
                data = buf.getvalue()
            else:
                raise RuntimeAttachmentError("This model does not support selection editing.")
    except RuntimeAttachmentError:
        raise
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, SyntaxError, ValueError) as exc:
        raise RuntimeAttachmentError("The selection or base image is invalid.") from exc
    return base, ("mask.png", data, "image/png")


async def selection(owner_id: str, images: list[InputImage], file_id: str, encoding: str | None) -> tuple[str, bytes, str]:
    """Validate and bind a selection to the first image. The mask never enters the reference list."""
    if not images or not encoding:
        raise RuntimeAttachmentError("A selection requires a supported model and reference image.")
    (mask,) = await input_images(owner_id, [file_id])
    images[0], part = await asyncio.to_thread(_checked_mask, images[0], mask, encoding)
    return part
