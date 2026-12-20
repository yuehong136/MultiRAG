"""Image generation drivers.

A driver takes a prompt and, when images are given, edits or works from them; one call covers both, as the
current image models and their SDKs do (Volcengine's ``images.generate(image=...)``, Gemini's image models,
Vercel AI SDK's ``generateImage``). It answers with the image bytes, what the provider said about each image,
and the usage it reported. Every other parameter (size, quality, background, ...) is the provider's own and
is passed on as given.

A driver also says which parameters its models take, once, as JSON Schema properties. The same declaration
makes the tool schema a chat model fills in and the form a builder fills in, as the per-model ``parameters``
of LobeHub's model cards and the ``supports`` of Cherry Studio's registry do.
"""

from __future__ import annotations

import base64
import re
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any

import httpx
from openai import APIStatusError, AsyncOpenAI

from common import image_providers
from common.image_providers import GeneratedImage, ImageRefusedError, ImageRequestError, ImageResult, InputImage, image_mime_type
from common.volc_auth import decode_volc_key

# Generating can take minutes at high quality; LibreChat allows the same five minutes for one image request.
REQUEST_TIMEOUT_SECONDS = 300.0


class Base(ABC):
    MAX_REFERENCES: int = 16
    # How to encode an edit selection. Absent on models that only take references.
    MASK_ENCODING: str | None = None
    # The cheapest request the provider's models take, for connection checks: a check is a real image.
    PROBE_PARAMS: dict[str, Any] = {}
    # What the models take besides the prompt and the images, by parameter name: ``enum`` where no other value
    # exists, ``examples`` for the usual values of a set that grows with the models.
    PARAMETERS: dict[str, dict[str, Any]] = {}
    # The parameters worth deciding for each request rather than once for a tool.
    PER_REQUEST: tuple[str, ...] = ()
    # Switches that turn a call into another kind of call: once a configuration turns one on, no parameter is
    # left to the request.
    PER_REQUEST_UNLESS: tuple[str, ...] = ()

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        self.model_name = model_name

    @classmethod
    def request_parameters(cls, fixed: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        """The parameters left to each request, given those a configuration has ``fixed``: a chat model decides them."""
        if any(fixed.get(name) is True for name in cls.PER_REQUEST_UNLESS):
            return {}
        return {name: cls.PARAMETERS[name] for name in cls.PER_REQUEST if name not in fixed}

    @classmethod
    def usage_note(cls, fixed: Mapping[str, Any]) -> str:
        """What a chat model must know to call a tool with these ``fixed`` parameters, when they change how it is called."""
        return ""

    @classmethod
    def needs_prompt(cls, fixed: Mapping[str, Any]) -> bool:
        """Whether a call with these ``fixed`` parameters has to say what to make."""
        return True

    @abstractmethod
    async def async_generate(self, prompt: str, images: list[InputImage] | None = None, **params: Any) -> ImageResult:
        """Images for ``prompt``; with ``images``, edits of them or new images made from them."""


class OpenAIImage(Base):
    """OpenAI's Images API through its SDK: ``images.generate``, or ``images.edit`` when images are given."""

    _FACTORY_NAME = "OpenAI"
    MASK_ENCODING = "alpha"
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


# Ark writes the request's own ID into every error message; it tells a reader of the message nothing.
_ARK_REQUEST_ID = re.compile(r"\s*Request ?id: ?[\w-]+\.?", re.IGNORECASE)


class VolcEngineImage(Base):
    """Volcengine Ark's image generation API for Seedream 5.5, the current Seedream.

    One endpoint generates, edits from up to ten reference images and splits an image into layers; which of
    them a request is follows from its body. It is called through the OpenAI SDK, as Ark's own guide and
    LobeHub call it, with Ark's fields in the request body as they are. Reference images go inline as data
    URLs, and the image comes back inline: the link Ark answers with otherwise expires after a day.
    """

    _FACTORY_NAME = "VolcEngine"
    MAX_REFERENCES = 10
    # The lowest of the price steps, which go by the pixels of the image.
    PROBE_PARAMS = {"size": "1K"}
    PARAMETERS = {
        "size": {
            "type": "string",
            "description": (
                "Resolution of the image: 1K, 1.5K or 2K (default), its shape then follows the prompt; or WIDTHxHEIGHT in pixels, "
                "with 921600 (1280x720) to 8294400 (2880x2880) pixels in total and an aspect ratio from 1:16 to 16:1. "
                "Usual sizes: 2048x2048 (square), 2816x1584 (16:9), 1584x2816 (9:16), 3840x2160 (4K). "
                "Splitting into layers takes 1K, 1.5K, 2K or auto (default) only."
            ),
            "examples": ["1K", "1.5K", "2K", "2048x2048", "2816x1584", "1584x2816", "2496x1664", "1664x2496", "3840x2160"],
        },
        "background": {
            "type": "string",
            "description": "Background of the image: transparent, opaque or auto (default). A transparent background needs the png format.",
            "enum": ["auto", "transparent", "opaque"],
        },
        "output_format": {"type": "string", "description": "File format of the image; png by default. Layers are always png.", "enum": ["png", "jpeg"]},
        "watermark": {"type": "boolean", "description": 'Whether the image carries the "AI 生成" mark in its lower right corner; it does by default.'},
        "seed": {"type": "integer", "description": "Seed of the generation, to repeat a result; -1 for a random one.", "minimum": -1, "maximum": 2147483647},
        "optimize_prompt_options": {
            "type": "object",
            "description": "How the prompt is rewritten before the image is made.",
            "properties": {"mode": {"type": "string", "description": "The rewriting mode; Seedream 5.5 has the standard one.", "enum": ["standard"]}},
        },
        "safety_identifier": {
            "type": "string",
            "description": "An identifier of the end user that stays the same for that user, for the provider's abuse detection; best a hash.",
            "maxLength": 64,
        },
        "layer_decomposition": {
            "type": "boolean",
            "description": "Split one image into a base image and layers instead of generating. Every call then needs exactly one image, and every layer is billed as an image.",
        },
        "layer_decomposition_options": {
            "type": "object",
            "description": "How an image is split into layers.",
            "properties": {
                "max_images": {"type": "integer", "description": "The most images one split returns, the base image included; 30 by default.", "minimum": 2, "maximum": 100},
                "text_recognition": {"type": "boolean", "description": "Whether a layer of text comes with its text, lines, fonts and colours."},
            },
        },
    }
    PER_REQUEST = ("size", "background")
    # A split takes no background and no size in pixels, and returns the image as it is.
    PER_REQUEST_UNLESS = ("layer_decomposition",)

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        super().__init__(key, model_name, base_url, **kwargs)
        # The endpoint a connection's credentials name is its chat model's: an image model is called by its own name.
        api_key, _, _ = decode_volc_key(key, model_name, use_endpoint=False)
        self.async_client = AsyncOpenAI(
            api_key=api_key, base_url=base_url or "https://ark.cn-beijing.volces.com/api/v3", timeout=REQUEST_TIMEOUT_SECONDS, max_retries=int(kwargs.get("max_retries", 0))
        )

    @classmethod
    def usage_note(cls, fixed: Mapping[str, Any]) -> str:
        if fixed.get("layer_decomposition") is not True:
            return ""
        return "This tool is set to split an image into layers instead of generating one: pass exactly one file ID in image_ids. The prompt may say which elements to split out."

    @classmethod
    def needs_prompt(cls, fixed: Mapping[str, Any]) -> bool:
        # A split works from the image alone.
        return fixed.get("layer_decomposition") is not True

    async def async_generate(self, prompt: str, images: list[InputImage] | None = None, **params: Any) -> ImageResult:
        body: dict[str, Any] = dict(params)
        if body.get("layer_decomposition") is not True:
            # Ark refuses the options of a split that is not asked for: a generation leaves them out.
            body.pop("layer_decomposition_options", None)
        if images:
            body["image"] = [f"data:{image.mime_type};base64,{base64.b64encode(image.data).decode('ascii')}" for image in images]
        try:
            response = await self.async_client.images.generate(model=self.model_name, prompt=prompt, response_format="b64_json", extra_body=body)
        except APIStatusError as error:
            code = error.code or ""
            message = error.body.get("message") if isinstance(error.body, dict) else None
            told = _ARK_REQUEST_ID.sub("", message).strip() if isinstance(message, str) else ""
            if "SensitiveContentDetected" in code or "RiskDetection" in code:
                stage = "input" if code.startswith("Input") else "output" if code.startswith("Output") else None
                raise ImageRefusedError(told or code, stage) from error
            if told and code.startswith(("InvalidParameter", "MissingParameter", "InvalidImageURL")):
                raise ImageRequestError(told) from error
            raise
        answer = response.to_dict()
        items = answer.get("data")
        if not isinstance(items, list):
            raise ValueError("The image model answered without an image")
        generated: list[GeneratedImage] = []
        for item in items:
            data = base64.b64decode(item.get("b64_json") or "") if isinstance(item, dict) else b""
            mime_type = image_mime_type(data)
            if mime_type is None:
                raise ValueError("The image model answered without an image")
            generated.append(GeneratedImage(data, mime_type, {name: value for name, value in item.items() if name not in ("b64_json", "url")}))
        if not generated:
            raise ValueError("The image model answered without an image")
        usage = answer.get("usage")
        return ImageResult(generated, usage if isinstance(usage, dict) else {})


class _NativeImage(Base):
    """HTTP adapters shared with the gateway, with clients owned by the bundle."""

    _FACTORY_NAME: str

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        super().__init__(key, model_name, base_url)
        self._key = key
        self._base_url = base_url
        self.async_client = httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=False)

    async def async_generate(self, prompt: str, images: list[InputImage] | None = None, **params: Any) -> ImageResult:
        return await image_providers.generate(self.async_client, self._FACTORY_NAME, self._key, self.model_name, self._base_url, prompt, images, timeout=REQUEST_TIMEOUT_SECONDS, **params)


class KlingImage(_NativeImage):
    _FACTORY_NAME = "Kling"
    MAX_REFERENCES = image_providers.MAX_REFERENCES[_FACTORY_NAME]
    PARAMETERS = image_providers.PARAMETERS[_FACTORY_NAME]
    PER_REQUEST = ("resolution", "aspect_ratio")


class WanImage(_NativeImage):
    _FACTORY_NAME = "Tongyi-Qianwen"
    MAX_REFERENCES = image_providers.MAX_REFERENCES[_FACTORY_NAME]
    PARAMETERS = image_providers.PARAMETERS[_FACTORY_NAME]
    PROBE_PARAMS = {"size": "1K", "n": 1}
    PER_REQUEST = ("size",)


class GeminiImage(_NativeImage):
    _FACTORY_NAME = "Gemini"
    MAX_REFERENCES = image_providers.MAX_REFERENCES[_FACTORY_NAME]
    MASK_ENCODING = image_providers.MASK_ENCODINGS[_FACTORY_NAME]
    PARAMETERS = image_providers.PARAMETERS[_FACTORY_NAME]
    PROBE_PARAMS = {"image_size": "1K"}
    PER_REQUEST = ("image_size", "aspect_ratio", "background")


class FluxImage(_NativeImage):
    _FACTORY_NAME = "BFL"
    MAX_REFERENCES = image_providers.MAX_REFERENCES[_FACTORY_NAME]
    MASK_ENCODING = image_providers.MASK_ENCODINGS[_FACTORY_NAME]
    PARAMETERS = image_providers.PARAMETERS[_FACTORY_NAME]
    PROBE_PARAMS = {"resolution": "1MP", "mode": "fast"}
    PER_REQUEST = ("mode", "resolution", "aspect_ratio")

    @classmethod
    def request_parameters(cls, fixed: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        offered = super().request_parameters(fixed)
        if "width" in fixed or "height" in fixed:
            offered.pop("resolution", None)
            offered.pop("aspect_ratio", None)
        return offered
