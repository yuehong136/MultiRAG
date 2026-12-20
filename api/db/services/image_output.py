"""Small, optional layout hints for private gallery outputs. No upstream text or URLs."""

import struct
from io import BytesIO
from typing import Any

from PIL import Image

from api.media.artwork_pixels import MAX_BYTES, PixelError, decode
from api.media.artwork_protocol import MAX_TOTAL_PIXELS
from common.image_providers import GeneratedImage


def _dimensions(data: bytes) -> dict[str, int]:
    # Header-only, in the display orientation used by the selection editor.
    # An unreadable hint must not discard a paid result.
    try:
        with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as image:
            width, height = image.size
            # PNG's override calls load() to scan chunks after pixel data.
            # Use the metadata already present in the header only.
            if Image.Image.getexif(image).get(274) in {5, 6, 7, 8}:
                width, height = height, width
            return {"width": width, "height": height}
    except (OSError, ValueError, SyntaxError, TypeError, struct.error, IndexError, OverflowError, Image.DecompressionBombError):
        return {}


def output_hints(images: list[GeneratedImage], *, ark_layers: bool) -> list[dict[str, Any]]:
    hints: list[dict[str, Any]] = [_dimensions(image.data) for image in images]
    if not ark_layers or len(images) < 2 or len(images) > 100 or not all(hints):
        return hints
    # A layer's own bitmap is often much larger than its destination. Only
    # publish a complete placement set in *output base* pixel coordinates.
    depths = [item.details.get("z_index") for item in images]
    if any(type(z) is not int or not 0 <= z < 100 for z in depths) or len(set(depths)) != len(images) or 0 not in depths:
        return hints
    canvas = hints[depths.index(0)]
    width, height = canvas["width"], canvas["height"]
    layers: list[dict[str, Any]] = []
    for image, z in zip(images, depths, strict=True):
        if z == 0:
            box = [0, 0, width, height]
        else:
            raw = image.details.get("bounding_box")
            supplied = raw.get("absolute") if isinstance(raw, dict) else None
            if not isinstance(supplied, list) or len(supplied) != 4 or any(type(n) is not int for n in supplied):
                return hints
            box = supplied
            left, top, right, bottom = box
            if not (0 <= left < right <= width and 0 <= top < bottom <= height):
                return hints
        layers.append({"z_index": z, "bounds": box})
    # Check the paid bytes once, off the event loop, before advertising a
    # complete set. An unreadable crop must never discard the paid batch.
    try:
        if sum(len(item.data) for item in images) > MAX_BYTES or sum(h["width"] * h["height"] for h in hints) > MAX_TOTAL_PIXELS:
            raise PixelError("over_budget")
        for item, hint in zip(images, hints, strict=True):
            decode(item.data, item.mime_type, (hint["width"], hint["height"])).close()
    except PixelError as exc:
        hints[0]["layer_problem"] = str(exc)
        return hints
    return [{**hint, "layer": layer} for hint, layer in zip(hints, layers, strict=True)]
