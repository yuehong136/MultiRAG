"""Bounded generated-image payloads on the authenticated API-to-worker stream."""

from __future__ import annotations

import base64

MAX_IMAGES = 8
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_TURN_BYTES = 16 * 1024 * 1024


def decode_reply_image(encoded: object, index: int, remaining: int) -> bytes | None:
    """A null slot reports an unavailable image. Never interpret payloads as URLs."""
    if index > MAX_IMAGES:
        raise ValueError("Invalid image count")
    if encoded is None:
        return None
    limit = min(remaining, MAX_IMAGE_BYTES)
    if index >= MAX_IMAGES or not isinstance(encoded, str) or len(encoded) > 4 * ((limit + 2) // 3):
        raise ValueError("Invalid image slot")
    data = base64.b64decode(encoded, validate=True)
    if len(data) > limit or not (data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")) or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")):
        raise ValueError("Invalid image data")
    return data
