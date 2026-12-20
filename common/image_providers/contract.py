"""Shared raster formats, model capabilities and provider outcomes."""

from dataclasses import dataclass, field
from typing import Any

from common import kling


class ImageRefusedError(Exception):
    """The provider's safety system refused the request; asking again in other words is not the answer.

    ``stage`` is where it refused, when the provider says: ``input`` for the prompt or the images given,
    ``output`` for the image it had made. OpenAI reports both as ``moderation_blocked``.
    """

    def __init__(self, message: str, stage: str | None = None) -> None:
        super().__init__(message)
        self.stage = stage


class ImageRequestError(Exception):
    """The provider refused the request for what it asks: a parameter it does not take, or a value out of range.

    The message is the provider's own account of what is wrong, without identifiers: whoever chose the
    parameters, a chat model included, can correct the request from it.
    """


def image_mime_type(data: bytes) -> str | None:
    """The image format the bytes are in, told from the bytes themselves; ``None`` when they are no image."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


@dataclass(frozen=True)
class InputImage:
    """An image to edit or to work from."""

    data: bytes = field(repr=False)
    mime_type: str
    name: str = "image"


@dataclass(frozen=True)
class GeneratedImage:
    data: bytes = field(repr=False)
    mime_type: str
    # What the provider said about this image besides its bytes (its size, its place among layers, ...), as it said it.
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ImageResult:
    images: list[GeneratedImage]
    # Provider-reported counts, normalized across protocols when needed. Missing token counts stay unknown.
    usage: dict[str, Any] = field(default_factory=dict)

    @property
    def total_tokens(self) -> int:
        total = self.usage.get("total_tokens")
        return total if isinstance(total, int) and not isinstance(total, bool) and total > 0 else 0


class ImageProviderError(Exception):
    """Sanitized failure safe to show at the HTTP boundary."""

    def __init__(self, status_code: int = 502) -> None:
        super().__init__("Image provider timed out." if status_code == 504 else "Image provider request failed.")
        self.status_code = status_code


class ImageQuotaError(ImageProviderError):
    """The provider explicitly rejected a new generation for insufficient quota."""


MODELS = {"Kling": kling.IMAGE_MODEL, "Tongyi-Qianwen": "wan2.7-image-pro", "Gemini": "gemini-nano-banana-3", "BFL": "flux-3.1-image"}
DEFAULT_BASES = {"Kling": kling.BASE, "Tongyi-Qianwen": "https://dashscope.aliyuncs.com", "Gemini": "https://generativelanguage.googleapis.com", "BFL": "https://api.bfl.ai"}
MASK_ENCODINGS: dict[str, str | None] = {"Kling": None, "Tongyi-Qianwen": None, "Gemini": "binary", "BFL": "grayscale"}
MAX_REFERENCES = {"Kling": 10, "Tongyi-Qianwen": 9, "Gemini": 14, "BFL": 10}


def _choice(description: str, values: str) -> dict[str, Any]:
    return {"type": "string", "description": description, "enum": values.split()}


PARAMETERS: dict[str, dict[str, dict[str, Any]]] = {
    "Kling": {
        "resolution": _choice("Image resolution.", "2k 4k 8k"),
        "aspect_ratio": _choice("Output aspect ratio.", "auto 16:9 9:16 1:1 4:3 3:4 3:2 2:3 21:9"),
        "n": {"type": "integer", "description": "Number of independent images.", "minimum": 1, "maximum": 9},
    },
    "Tongyi-Qianwen": {
        "size": {
            "type": "string",
            "description": "1K, 2K or 4K (text only), or WIDTH*HEIGHT in pixels. 768² to 4096² pixels (2048² for edits), aspect ratio within 8:1.",
            "pattern": r"^(?:[124]K|[1-9][0-9]{2,4}\*[1-9][0-9]{2,4})$",
            "examples": ["1K", "2K", "4K", "1280*720"],
        },
        "n": {"type": "integer", "description": "Number of output images.", "minimum": 1, "maximum": 4},
        "seed": {"type": "integer", "description": "Seed to help repeat a result.", "minimum": 0, "maximum": 2147483647},
        "watermark": {"type": "boolean", "description": "Show the provider's AI generation mark."},
    },
    "Gemini": {
        "image_size": _choice("Output resolution.", "1K 2K 4K 8K"),
        "aspect_ratio": _choice("Output aspect ratio.", "1:1 1:4 1:8 2:3 3:2 3:4 4:1 4:3 4:5 5:4 8:1 9:16 16:9 21:9"),
        "background": _choice("Background transparency.", "auto transparent opaque"),
    },
    "BFL": {
        "mode": _choice("Balance speed and detail.", "quality fast"),
        "resolution": _choice("Output resolution or pixel area. Omit for an exact width and height.", "auto match_first_image 1MP 2MP 4MP 8MP 12MP 16MP 1k 2k 4k hd fhd qhd uhd"),
        "aspect_ratio": _choice("Output aspect ratio. Omit for an exact width and height.", "auto match_first_image 21:9 2:1 16:9 3:2 7:5 4:3 5:4 1:1 4:5 3:4 5:7 2:3 9:16 1:2 9:21"),
        "width": {"type": "integer", "description": "Exact width in pixels. Requires height.", "minimum": 177, "maximum": 11600},
        "height": {"type": "integer", "description": "Exact height in pixels. Requires width.", "minimum": 177, "maximum": 11600},
        "output_format": _choice("File format.", "jpeg png"),
    },
}
