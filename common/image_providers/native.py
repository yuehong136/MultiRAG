"""Native single-turn image operations for the platform and gateway. No model routing or automatic retries."""

import asyncio
import base64
import math
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from jsonschema import Draft202012Validator

from common import kling

from .contract import MASK_ENCODINGS, MAX_REFERENCES, MODELS, PARAMETERS, GeneratedImage, ImageProviderError, ImageRefusedError, ImageRequestError, ImageResult, InputImage, image_mime_type
from .transport import MAX_RESULT_BYTES, call, download, endpoint, poll_target, raster


def _integer(value: object) -> bool:
    return type(value) is int and value >= 0


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _items(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ImageProviderError()
    return value


def _inline(image: InputImage) -> str:
    return f"data:{image.mime_type};base64,{base64.b64encode(image.data).decode('ascii')}"


def validate_options(provider: str, prompt: str, references: int, has_mask: bool, options: dict[str, Any]) -> None:
    """Validate option combinations after schema checks, before reserving or sending a paid request."""
    if provider == "Kling":
        ascii_count = sum(char.isascii() for char in prompt)
        english, other = (10000, 4200) if references >= 8 else (50000, 21000)
        if ascii_count * other + (len(prompt) - ascii_count) * english > english * other:
            raise ImageRequestError("Kling prompt too long for the number of references.")
    if provider == "Tongyi-Qianwen":
        if len(prompt) > 5000:
            raise ImageRequestError("Wan prompts are limited to 5000 characters.")
        size = options.get("size", "2K")
        if "*" in size:
            width, height = map(int, size.split("*"))
            if max(width, height) > 8 * min(width, height) or not 768**2 <= width * height <= (2048 if references else 4096) ** 2:
                raise ImageRequestError("Wan image dimensions are out of range.")
        elif references and size == "4K":
            raise ImageRequestError("Wan edits support 1K or 2K.")
    if provider == "BFL":
        if has_mask and references > 9:
            raise ImageRequestError("FLUX accepts up to nine references with a selection.")
        if not references and "match_first_image" in options.values():
            raise ImageRequestError("Matching a reference requires an image.")
        if "width" in options or "height" in options:
            if not {"width", "height"} <= options.keys() or "resolution" in options or "aspect_ratio" in options:
                raise ImageRequestError("Set width and height together, without resolution or aspect ratio.")
            width, height = options["width"], options["height"]
            if max(width, height) > 8 * min(width, height) or not 250000 <= width * height <= 16822272:
                raise ImageRequestError("FLUX image dimensions are out of range.")


def _validate(provider: str, prompt: str, images: list[InputImage], options: dict[str, Any]) -> InputImage | None:
    mask = options.pop("mask", None)
    if not prompt.strip():
        raise ImageRequestError("A nonempty prompt is required.")
    if "n" not in PARAMETERS[provider] and "n" in options and type(options["n"]) is int and options["n"] == 1:
        del options["n"]
    spec = PARAMETERS[provider]
    if any(name not in spec or not Draft202012Validator(spec[name]).is_valid(value) or (spec[name]["type"] == "integer" and type(value) is not int) for name, value in options.items()):
        raise ImageRequestError("Unsupported image parameter or value.")
    if len(images) > MAX_REFERENCES[provider]:
        raise ImageRequestError("Too many reference images.")
    validate_options(provider, prompt, len(images), mask is not None, options)
    for image in images:
        if image_mime_type(image.data) != image.mime_type or (provider != "Gemini" and len(image.data) > 20 * 1024 * 1024):
            raise ImageRequestError("Unsupported or oversized input image.")
    if mask is None:
        return None
    if not images or not MASK_ENCODINGS[provider]:
        raise ImageRequestError("A selection requires a base image and a compatible model.")
    if not isinstance(mask, tuple) or len(mask) != 3 or not isinstance(mask[1], bytes) or mask[2] != "image/png" or image_mime_type(mask[1]) != "image/png":
        raise ImageRequestError("The selection must be a PNG.")
    return InputImage(mask[1], mask[2], "mask.png")


async def _kling(client: httpx.AsyncClient, key: str, base_url: str | None, prompt: str, images: list[InputImage], options: dict[str, Any]) -> ImageResult:
    # https://klingai.com/document-api/api/image/4-0/image-generation
    try:
        kling.check_connection(key, base_url)
    except ValueError:
        raise ImageRequestError("Invalid Kling connection.") from None
    contents = [{"type": "prompt", "text": prompt}]
    for index, image in enumerate(images, start=1):
        if not await asyncio.to_thread(kling.reference_valid, image.data):
            raise ImageRequestError("Kling references must be JPEG or PNG, at least 300 px per side, with an aspect ratio between 2:5 and 5:2.")
        contents.append({"type": "refer_image", "url": base64.b64encode(image.data).decode("ascii"), "id": f"image_{index}"})
    headers = {"Authorization": f"Bearer {key}"}
    body = {"contents": contents, "settings": {"result_type": "single", "n": 1, "resolution": "2k", **options}}
    response = await call(client, endpoint("Kling", base_url), headers, body)
    try:
        submitted = kling.task(response)
        if submitted["status"] == "failed":
            raise ImageJobFailed(422)
        identifier = submitted["id"]
        while True:
            try:
                response = await call(client, f"{kling.BASE}/tasks?task_ids={identifier}", headers)
            except (ImageRequestError, ImageRefusedError, ImageProviderError) as exc:
                # An error reading an accepted task cannot establish whether it was billed or completed.
                raise ImageProviderError(504 if getattr(exc, "status_code", None) == 504 else 502) from None
            task = kling.task(response, identifier)
            if task["status"] == "failed":
                raise ImageJobFailed(422)
            if task["status"] == "succeeded":
                break
            await asyncio.sleep(3)
    except ValueError:
        raise ImageProviderError() from None
    outputs = [item for item in _items(task.get("outputs")) if item.get("type") == "image"]
    if not 1 <= len(outputs) <= options.get("n", 1):
        raise ImageProviderError()
    remaining = MAX_RESULT_BYTES
    results = []
    for output in outputs:
        made = await download(client, "Kling", output.get("url"), remaining)
        remaining -= len(made.data)
        results.append(made)
    return ImageResult(results, {"generated_images": len(results)})


async def _wan(client: httpx.AsyncClient, key: str, base_url: str | None, prompt: str, images: list[InputImage], options: dict[str, Any]) -> ImageResult:
    # https://help.aliyun.com/zh/model-studio/wan-image-generation-and-editing-api-reference
    content = [{"image": _inline(image)} for image in images]
    content.append({"text": prompt})
    body = {"model": MODELS["Tongyi-Qianwen"], "input": {"messages": [{"role": "user", "content": content}]}, "parameters": options}
    answer = await call(client, endpoint("Tongyi-Qianwen", base_url), {"Authorization": f"Bearer {key}"}, body)
    output = _object(answer.get("output"))
    if output.get("finished") is False:
        raise ImageProviderError()
    urls = []
    for choice in _items(output.get("choices")):
        if choice.get("finish_reason") in ("content_filter", "safety"):
            raise ImageRefusedError("Image output blocked.", "output")
        for part in _items(_object(choice.get("message")).get("content")):
            if "image" in part:
                urls.append(part["image"])
    if not urls or len(urls) > options.get("n", 1):
        raise ImageProviderError()
    results = []
    remaining = MAX_RESULT_BYTES
    for url in urls:
        result = await download(client, "Tongyi-Qianwen", url, remaining)
        results.append(result)
        remaining -= len(result.data)
    usage = _object(answer.get("usage"))
    counts = {k: v for k, v in usage.items() if k in ("input_tokens", "output_tokens", "total_tokens", "image_count") and _integer(v)}
    return ImageResult(results, {**counts, "generated_images": counts.get("image_count", len(results)), "input_images": len(images)})


def _gemini_usage(reported: dict[str, Any]) -> dict[str, Any]:
    # Unlike the image tokens in candidatesTokensDetails, thoughtsTokenCount is outside candidatesTokenCount.
    usage: dict[str, Any] = {}
    for field, target in (("promptTokenCount", "input_tokens"), ("candidatesTokenCount", "output_tokens"), ("totalTokenCount", "total_tokens")):
        if _integer(reported.get(field)):
            usage[target] = reported[field]
    for field, target in (("promptTokensDetails", "input_tokens_details"), ("candidatesTokensDetails", "output_tokens_details")):
        split: dict[str, int] = {}
        if isinstance(reported.get(field), list):
            for row in reported[field]:
                if isinstance(row, dict) and row.get("modality") in ("TEXT", "IMAGE") and _integer(row.get("tokenCount")):
                    name = row["modality"].lower() + "_tokens"
                    split[name] = split.get(name, 0) + row["tokenCount"]
        if split:
            usage[target] = split
    thoughts = reported.get("thoughtsTokenCount")
    if _integer(thoughts) and "output_tokens" in usage:
        usage["output_tokens"] += thoughts
        detail = usage.setdefault("output_tokens_details", {})
        detail["reasoning_tokens"] = thoughts
        if thoughts and "image_tokens" not in detail and "text_tokens" not in detail:
            # IMAGE is the only requested response modality.
            detail["image_tokens"] = reported["candidatesTokenCount"]
    return usage


def _gemini_result(answer: dict[str, Any]) -> ImageResult:
    if _object(answer.get("promptFeedback")).get("blockReason"):
        raise ImageRefusedError("Image input blocked.", "input")
    made: list[GeneratedImage] = []
    remaining = MAX_RESULT_BYTES
    for candidate in _items(answer.get("candidates")):
        if candidate.get("finishReason") in ("SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT", "IMAGE_RECITATION", "RECITATION", "SPII"):
            raise ImageRefusedError("Image output blocked.", "output")
        for part in _items(_object(candidate.get("content")).get("parts")):
            if part.get("thought") or "inlineData" not in part:
                continue
            encoded = _object(part["inlineData"]).get("data")
            if not isinstance(encoded, str) or len(encoded) > (remaining + 2) // 3 * 4:
                raise ImageProviderError()
            try:
                data = base64.b64decode(encoded, validate=True)
            except ValueError:
                raise ImageProviderError() from None
            if len(data) > remaining:
                raise ImageProviderError()
            remaining -= len(data)
            made.append(raster(data))
    if not made:
        raise ImageProviderError()
    return ImageResult(made, _gemini_usage(_object(answer.get("usageMetadata"))))


async def _gemini(client: httpx.AsyncClient, key: str, base_url: str | None, prompt: str, images: list[InputImage], mask: InputImage | None, options: dict[str, Any]) -> ImageResult:
    # https://ai.google.dev/api/generate-content  Part.imageMetadata.referenceType
    config = {k: options[name] for name, k in (("aspect_ratio", "aspectRatio"), ("image_size", "imageSize")) if name in options}
    if "background" in options:
        config["background"] = options["background"].upper()
    parts: list[dict[str, Any]] = []
    for image in [*images, *([mask] if mask else [])]:
        parts.append({"inlineData": {"mimeType": image.mime_type, "data": base64.b64encode(image.data).decode("ascii")}})
    if mask:
        parts[0]["imageMetadata"] = {"referenceType": "BASE_IMAGE"}
        parts[-1]["imageMetadata"] = {"referenceType": "MASK"}
    parts.append({"text": prompt})
    body = {"contents": [{"role": "user", "parts": parts}], "generationConfig": {"responseModalities": ["IMAGE"], "imageConfig": config}}
    answer = await call(client, endpoint("Gemini", base_url), {"x-goog-api-key": key}, body, limit=MAX_RESULT_BYTES * 4 // 3 + 65536)
    return await asyncio.to_thread(_gemini_result, answer)


async def submit_flux(client: httpx.AsyncClient, key: str, base_url: str | None, prompt: str, images: list[InputImage] | None = None, **params: Any) -> str:
    """Submit once. Retain only the checked polling URL, never a signed delivery URL."""
    # https://docs.bfl.ai/api-reference/utility/generate-an-image-with-flux-3-1
    images = images or []
    mask = _validate("BFL", prompt, images, params)
    body = {"prompt": prompt, **params}
    if images:
        body["images"] = [_inline(image) for image in images]
    if mask:
        body["mask"] = _inline(mask)
        body.setdefault("output_format", "png")
    answer = await call(client, endpoint("BFL", base_url), {"x-key": key}, body)
    url = poll_target(answer.get("polling_url"))
    if answer.get("id") != url.params["id"]:
        raise ImageProviderError()
    return str(url)


class ImageJobFailed(ImageProviderError):
    """The vendor explicitly terminated an accepted job. Retrying a download cannot help."""


_Settlement = Callable[[dict[str, Any]], Awaitable[None]]


async def fetch_flux(client: httpx.AsyncClient, key: str, polling_url: str, *, on_flux_settled: _Settlement | None = None) -> ImageResult | None:
    """Poll once. Only a matching completed job may supply a download."""
    url = poll_target(polling_url)
    answer = await call(client, url, {"x-key": key})
    if answer.get("id") != url.params["id"]:
        raise ImageProviderError()
    status = answer.get("status")
    if status in ("Pending", "Reasoning", "Generating"):
        return None
    if status in ("Request Moderated", "Content Moderated"):
        raise ImageRefusedError("FLUX request blocked.", "input" if status == "Request Moderated" else "output")
    if status in ("Error", "No Card Generated"):
        raise ImageJobFailed()
    if status != "Ready":
        raise ImageProviderError()
    # Only settled credits from get_result. The submission estimate can differ.
    usage: dict[str, Any] = {"generated_images": 1}
    cost = answer.get("cost")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and 0 <= cost < 1_000_000 and math.isfinite(cost):
        usage["cost"] = cost
    # Billing settles on Ready, independently of the signed download. The caller
    # must deduplicate deliveries of the same settlement across recovery attempts.
    if on_flux_settled is not None:
        await on_flux_settled(usage.copy())
    made = await download(client, "BFL", _object(answer.get("result")).get("sample"))
    return ImageResult([made], usage)


async def generate(
    client: httpx.AsyncClient,
    provider: str,
    key: str,
    model_name: str,
    base_url: str | None,
    prompt: str,
    images: list[InputImage] | None = None,
    *,
    timeout: float = 300.0,
    on_flux_settled: _Settlement | None = None,
    **params: Any,
) -> ImageResult:
    """One deadline covers submission, any polling, and all result downloads."""
    if provider not in MODELS or model_name != MODELS[provider]:
        raise ImageRequestError("Unsupported image model for this provider.")
    try:
        async with asyncio.timeout(timeout):
            if provider == "BFL":
                url = await submit_flux(client, key, base_url, prompt, images, **params)
                while True:
                    result = await fetch_flux(client, key, url, on_flux_settled=on_flux_settled)
                    if result is not None:
                        return result
                    await asyncio.sleep(1)
            images = images or []
            mask = _validate(provider, prompt, images, params)
            if provider == "Kling":
                return await _kling(client, key, base_url, prompt, images, params)
            if provider == "Gemini":
                return await _gemini(client, key, base_url, prompt, images, mask, params)
            return await _wan(client, key, base_url, prompt, images, params)
    except TimeoutError:
        raise ImageProviderError(504) from None
