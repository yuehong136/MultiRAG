"""Image generation drivers.

A driver takes a prompt and, when images are given, edits or works from them; one call covers both, as the
current image models and their SDKs do (Volcengine's ``images.generate(image=...)``, Gemini's image models,
Vercel AI SDK's ``generateImage``). It answers with the image bytes and the usage the provider reported.
Every other parameter (size, quality, background, ...) is the provider's own and is passed on as given.

A driver also says which parameters its models take, once, as JSON Schema properties. The same declaration
makes the tool schema a chat model fills in and the form a builder fills in, as the per-model ``parameters``
of LobeHub's model cards and the ``supports`` of Cherry Studio's registry do.
"""

from __future__ import annotations

import base64
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from openai import APIStatusError, AsyncOpenAI

# Generating can take minutes at high quality; LibreChat allows the same five minutes for one image request.
REQUEST_TIMEOUT_SECONDS = 300.0


class ImageRefusedError(Exception):
    """The provider's safety system refused the request; asking again in other words is not the answer.

    ``stage`` is where it refused, when the provider says: ``input`` for the prompt or the images given,
    ``output`` for the image it had made. OpenAI reports both as ``moderation_blocked``.
    """

    def __init__(self, message: str, stage: str | None = None) -> None:
        super().__init__(message)
        self.stage = stage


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

    data: bytes
    mime_type: str
    name: str = "image"


@dataclass(frozen=True)
class GeneratedImage:
    data: bytes
    mime_type: str


@dataclass(frozen=True)
class ImageResult:
    images: list[GeneratedImage]
    # The provider's usage object as it reported it; empty when it reported none.
    usage: dict[str, Any] = field(default_factory=dict)

    @property
    def total_tokens(self) -> int:
        total = self.usage.get("total_tokens")
        return total if isinstance(total, int) and not isinstance(total, bool) and total > 0 else 0


class Base(ABC):
    # The cheapest request the provider's models take, for connection checks: a check is a real image.
    PROBE_PARAMS: dict[str, Any] = {}
    # What the models take besides the prompt and the images, by parameter name: ``enum`` where no other value
    # exists, ``examples`` for the usual values of a set that grows with the models.
    PARAMETERS: dict[str, dict[str, Any]] = {}
    # The parameters worth deciding for each request rather than once for a tool.
    PER_REQUEST: tuple[str, ...] = ()

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        self.model_name = model_name

    @abstractmethod
    async def async_generate(self, prompt: str, images: list[InputImage] | None = None, **params: Any) -> ImageResult:
        """Images for ``prompt``; with ``images``, edits of them or new images made from them."""


class OpenAIImage(Base):
    """OpenAI's Images API through its SDK: ``images.generate``, or ``images.edit`` when images are given."""

    _FACTORY_NAME = "OpenAI"
    PROBE_PARAMS = {"size": "1024x1024", "quality": "low"}
    PARAMETERS = {
        "size": {
            "type": "string",
            "description": "Size of the image as WIDTHxHEIGHT in pixels, or auto (default). Usual sizes: 1024x1024 (square), 1536x1024 (landscape), 1024x1536 (portrait).",
            "examples": ["auto", "1024x1024", "1536x1024", "1024x1536"],
        },
        "quality": {
            "type": "string",
            "description": "Rendering quality: low, medium, high or auto (default); the newest models also take xhigh and max. Higher quality costs more and takes longer.",
            "examples": ["auto", "low", "medium", "high", "xhigh", "max"],
        },
        "background": {
            "type": "string",
            "description": "Background of the image: transparent, opaque or auto (default). A transparent background needs the png or webp format.",
            "enum": ["auto", "transparent", "opaque"],
        },
        "output_format": {"type": "string", "description": "File format of the image; png by default.", "enum": ["png", "jpeg", "webp"]},
        "output_compression": {"type": "integer", "description": "Compression of a jpeg or webp image, from 0 to 100.", "minimum": 0, "maximum": 100},
        "moderation": {
            "type": "string",
            "description": "How strictly the prompt and the image are moderated when an image is generated. Editing an image has no such setting.",
            "enum": ["auto", "low"],
        },
        "n": {"type": "integer", "description": "How many images one call makes.", "minimum": 1, "maximum": 10},
    }
    # The three LibreChat's OpenAI image tools let the model set.
    PER_REQUEST = ("size", "quality", "background")
    # ``images.edit`` has no such parameter: an edit leaves these out instead of failing on a setting made for generations.
    GENERATION_ONLY = frozenset({"moderation"})

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        super().__init__(key, model_name, base_url, **kwargs)
        self.async_client = AsyncOpenAI(api_key=key, base_url=base_url or "https://api.openai.com/v1", timeout=REQUEST_TIMEOUT_SECONDS, max_retries=int(kwargs.get("max_retries", 0)))

    async def async_generate(self, prompt: str, images: list[InputImage] | None = None, **params: Any) -> ImageResult:
        try:
            if images:
                files = [(image.name, image.data, image.mime_type) for image in images]
                accepted = {name: value for name, value in params.items() if name not in self.GENERATION_ONLY}
                response = await self.async_client.images.edit(model=self.model_name, prompt=prompt, image=files, **accepted)
            else:
                response = await self.async_client.images.generate(model=self.model_name, prompt=prompt, **params)
        except APIStatusError as error:
            if error.code != "moderation_blocked":
                raise
            details = error.body.get("moderation_details") if isinstance(error.body, dict) else None
            stage = details.get("moderation_stage") if isinstance(details, dict) else None
            raise ImageRefusedError(str(error), stage if stage in ("input", "output") else None) from error
        generated: list[GeneratedImage] = []
        for item in response.data or []:
            # The current image models answer with the image itself, never with a link to it.
            data = base64.b64decode(item.b64_json or "")
            mime_type = image_mime_type(data)
            if mime_type is None:
                raise ValueError("The image model answered without an image")
            generated.append(GeneratedImage(data, mime_type))
        if not generated:
            raise ValueError("The image model answered without an image")
        return ImageResult(generated, response.usage.model_dump(exclude_none=True) if response.usage else {})
