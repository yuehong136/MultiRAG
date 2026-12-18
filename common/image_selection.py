"""Consistent image parameter validation and selection coordinates across authenticated APIs."""

from io import BytesIO
from typing import Any

from jsonschema import Draft202012Validator
from PIL import Image, ImageOps, UnidentifiedImageError

from common.image_providers import ImageRequestError, InputImage

_MAX_PIXELS = 8192 * 8192


def checked_mask(base: InputImage, mask: InputImage, encoding: str) -> tuple[InputImage, tuple[str, bytes, str]]:
    """The Web editor sends transparent pixels for the area to edit in display orientation."""
    if mask.mime_type != "image/png" or len(mask.data) >= 4_000_000:
        raise ImageRequestError("The selection must be a PNG smaller than 4 MB.")
    try:
        with Image.open(BytesIO(base.data)) as source, Image.open(BytesIO(mask.data)) as overlay:
            if any(image.width * image.height > _MAX_PIXELS or getattr(image, "is_animated", False) for image in (source, overlay)):
                raise ImageRequestError("Unsupported image dimensions or animation.")
            if overlay.format != "PNG" or "A" not in overlay.getbands():
                raise ImageRequestError("A selection requires a PNG alpha channel.")
            normalized = ImageOps.exif_transpose(source)
            if overlay.size != normalized.size:
                raise ImageRequestError("The selection must match the first image.")
            alpha = overlay.getchannel("A")
            if alpha.getextrema()[0] != 0:
                raise ImageRequestError("The selection is empty.")
            if source.format != "PNG" or source.getexif().get(274, 1) != 1:
                buf = BytesIO()
                normalized.convert("RGBA").save(buf, format="PNG")
                if buf.tell() >= 50_000_000:
                    raise ImageRequestError("The normalized image is too large.")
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
                raise ImageRequestError("This model does not support selection editing.")
    except ImageRequestError:
        raise
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, SyntaxError, ValueError) as exc:
        raise ImageRequestError("The selection or base image is invalid.") from exc
    return base, ("mask.png", data, "image/png")


def _closed(schema: dict[str, Any]) -> dict[str, Any]:
    """Do not pass arbitrary SDK options, credentials or transport overrides."""
    if schema.get("type") == "object":
        return {**schema, "properties": {k: _closed(v) for k, v in schema.get("properties", {}).items()}, "additionalProperties": False}
    if schema.get("type") == "array":
        return {**schema, "items": _closed(schema["items"])}
    if schema.get("type") == "string":
        return {"maxLength": 1024, **schema}
    return schema


def validate_image_parameters(properties: dict[str, dict[str, Any]], params: dict[str, Any]) -> None:
    specification = _closed({"type": "object", "properties": properties})
    if not Draft202012Validator(specification).is_valid(params):
        raise ImageRequestError("invalid_parameters")
