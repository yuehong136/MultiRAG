"""Kling task protocol shared by image and video generation (China API)."""

import re
from io import BytesIO
from typing import Any
from uuid import uuid4

from PIL import Image

BASE = "https://api-beijing.klingai.com"
IMAGE_MODEL = "kling-image-4.0"
PREVIEW_MODEL = "kling-4.5-preview"
VIDEO_MODELS = ("kling-4.0", "kling-4.0-flash", PREVIEW_MODEL)
QUOTA_CODES = (1101, 1102)
IMAGE_PATH = "/image-generation/kling-4.0"
# Signed delivery URLs are never API destinations and must receive no credentials.
DELIVERY_HOST = re.compile(r"[pv][0-9]+-kling\.(?:klingai|kechuangai)\.com")


def check_connection(key: str, base: str | None) -> None:
    if base and base.rstrip("/") != BASE:
        raise ValueError("Kling requires the official Beijing endpoint")
    if not re.fullmatch(r"[A-Za-z0-9._~-]+", key):
        raise ValueError("Kling requires a single API key")


def probe_url() -> str:
    # Query a fresh external ID, so no prompts, outputs or other account history are requested.
    return f"{BASE}/tasks?external_task_ids={uuid4().hex}"


def _data(response: dict[str, Any]) -> object:
    if type(response.get("code")) is not int or response["code"] != 0:
        raise ValueError("Kling request failed")
    return response.get("data")


def check_probe(response: dict[str, Any]) -> None:
    if not isinstance(_data(response), list):
        raise ValueError("Invalid Kling query response")


def task(response: dict[str, Any], expected: str | None = None) -> dict[str, Any]:
    result = _data(response)
    if expected is not None:
        if not isinstance(result, list) or len(result) != 1:
            raise ValueError("Missing Kling task")
        result = result[0]
    if not isinstance(result, dict) or not isinstance(result.get("id"), str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", result["id"]):
        raise ValueError("Invalid Kling task")
    if expected is not None and expected != result["id"]:
        raise ValueError("Unexpected Kling task")
    if result.get("status") not in ("submitted", "processing", "succeeded", "failed"):
        raise ValueError("Invalid Kling status")
    return result


def reference_valid(content: bytes) -> bool:
    try:
        with Image.open(BytesIO(content), formats=("JPEG", "PNG")) as image:
            w, h = image.size
            return min(w, h) >= 300 and max(w, h) <= 2.5 * min(w, h) and not getattr(image, "is_animated", False)
    except (OSError, SyntaxError, TypeError, ValueError, Image.DecompressionBombError):
        return False
