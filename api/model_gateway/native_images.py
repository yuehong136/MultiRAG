"""Translate the gateway's image requests to the same pinned drivers used by chat and the gallery."""

import asyncio
import base64
import re
import time
from typing import Any

import httpx

from api.model_gateway import errors
from api.model_gateway.catalog import UpstreamTarget
from api.model_gateway.multipart import Field, Form
from api.model_gateway.store import RequestLogEntry
from api.model_gateway.usage import image_usage_from_payload
from common import image_providers as providers
from common.image_pricing import native_image_cost
from common.image_providers import ImageProviderError, ImageRefusedError, ImageRequestError, ImageResult, InputImage
from common.image_selection import checked_mask, validate_image_parameters


def _form_value(name: str, value: str, schema: dict[str, dict[str, Any]]) -> str | bool | int:
    kind = schema.get(name, {}).get("type")
    if (kind == "integer" or name == "n") and re.fullmatch(r"[0-9]{1,10}", value):
        return int(value)
    if (kind == "boolean" or name == "stream") and value in ("false", "true"):
        return value == "true"
    return value


async def _parts(provider: str, form: Form) -> tuple[dict[str, Any], list[InputImage], InputImage | None]:
    values: dict[str, Any] = {}
    images: list[InputImage] = []
    mask = None
    for name, part in form.parts:
        if isinstance(part, Field):
            if name in values or name in ("image", "image[]", "mask"):
                raise ImageRequestError("Send each field once, and images and masks as files.")
            try:
                values[name] = _form_value(name, part.data.decode("utf-8"), providers.PARAMETERS[provider])
            except UnicodeDecodeError:
                raise ImageRequestError("Use UTF-8 text fields.") from None
            continue
        if name not in ("image", "image[]", "mask") or (name == "mask" and mask is not None):
            raise ImageRequestError("Use image or image[] for references, with at most one mask.")
        if name != "mask" and len(images) >= providers.MAX_REFERENCES[provider]:
            raise ImageRequestError("Too many reference images.")
        await part.seek(0)
        data = await part.read()
        mime = providers.image_mime_type(data)
        if not mime:
            raise ImageRequestError("Upload a PNG, JPEG or WebP image.")
        if name == "mask":
            mask = InputImage(data, mime, "mask.png")
        else:
            images.append(InputImage(data, mime))
    if not images:
        raise ImageRequestError("An edit requires a reference image.")
    return values, images, mask


def _size(provider: str, params: dict[str, Any]) -> None:
    """Support explicit pixel dimensions only where there is a corresponding upstream option."""
    size = params.get("size")
    if size == "auto":
        del params["size"]
        return
    if not isinstance(size, str) or not (match := re.fullmatch(r"([1-9]\d{2,4})x([1-9]\d{2,4})", size, re.ASCII)):
        return
    width, height = map(int, match.groups())
    if provider == "Tongyi-Qianwen":
        params["size"] = f"{width}*{height}"
    elif provider == "BFL":
        if {"width", "height", "resolution", "aspect_ratio"} & params.keys():
            raise ImageRequestError("Choose size or the native resolution options.")
        del params["size"]
        params.update(width=width, height=height)
    elif provider == "Gemini":
        if {"image_size", "aspect_ratio"} & params.keys() or max(width, height) not in (1024, 2048, 4096, 8192):
            raise ImageRequestError("Choose a 1K, 2K, 4K or 8K image_size and aspect_ratio, or use size.")
        for aspect in providers.PARAMETERS[provider]["aspect_ratio"]["enum"]:
            x, y = map(int, aspect.split(":"))
            if abs(width * y - height * x) <= max(x, y):
                del params["size"]
                params.update(aspect_ratio=aspect, image_size=f"{max(width, height) // 1024}K")
                return
        raise ImageRequestError("Unsupported image ratio. Use image_size and aspect_ratio.")


def _serialize(result: ImageResult, requested: int) -> httpx.Response:
    # One Gemini candidate may include more image parts than the user requested.
    # Limit delivery to the admitted count, but retain full upstream usage.
    usage = dict(result.usage)
    if len(result.images) > requested:
        usage.setdefault("generated_images", len(result.images))
    data = [{"b64_json": base64.b64encode(image.data).decode("ascii"), "size": image.details["size"]} for image in result.images[:requested]]
    return httpx.Response(200, json={"created": int(time.time()), "data": data, "usage": usage})


async def generate(
    client: httpx.AsyncClient,
    upstream: UpstreamTarget,
    entry: RequestLogEntry,
    payload: dict[str, Any],
    form: Form | None,
    timeout: float,
) -> httpx.Response:
    provider, model = upstream.factory, upstream.model_name

    async def on_flux_settled(usage: dict[str, Any]) -> None:
        # A provider can charge even if its subsequent signed download never completes.
        entry.native_image = True
        entry.usage = image_usage_from_payload({"usage": usage})
        entry.reported_cost = native_image_cost(provider, model, usage, base_url=upstream.base_url)

    try:
        if form is not None:
            params, images, mask = await _parts(provider, form)
        else:
            params, images, mask = dict(payload), [], None
        params.pop("model", None)
        params.pop("user", None)
        prompt = params.pop("prompt", "")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 32000 or "\x00" in prompt:
            raise ImageRequestError("A text prompt of up to 32000 characters is required.")
        if params.pop("stream", False) is not False or params.pop("response_format", "b64_json") != "b64_json":
            raise ImageRequestError("This model returns non-streaming b64_json images.")
        if "n" not in providers.PARAMETERS[provider] and type(params.get("n")) is int and params["n"] == 1:
            del params["n"]
        _size(provider, params)
        validate_image_parameters(providers.PARAMETERS[provider], params)
        if mask is not None:
            encoding = providers.MASK_ENCODINGS[provider]
            if not encoding:
                raise ImageRequestError("This model does not accept a mask.")
            images[0], params["mask"] = await asyncio.to_thread(checked_mask, images[0], mask, encoding)
        result = await providers.generate(client, provider, upstream.api_key, model, upstream.base_url, prompt, images, timeout=timeout, on_flux_settled=on_flux_settled, **params)
    except ImageRequestError as exc:
        raise errors.invalid_request(str(exc), code="invalid_image_request") from None
    except ImageRefusedError:
        raise errors.invalid_request("The image request was blocked by the provider.", code="moderation_blocked") from None
    except providers.ImageQuotaError:
        raise errors.GatewayError(429, "Check the provider's API quota or billing.", error_type="upstream_error", code="insufficient_quota", headers=errors.FINAL) from None
    except ImageProviderError as exc:
        if exc.status_code in (401, 403):
            raise errors.upstream_auth_error() from None
        # The vendor may already have accepted and charged for this request.
        error = errors.upstream_timeout() if exc.status_code == 504 else errors.upstream_error(exc.status_code)
        error.headers.update(errors.FINAL)
        raise error from None
    entry.native_image = True
    entry.reported_cost = native_image_cost(provider, model, result.usage, base_url=upstream.base_url)
    return await asyncio.to_thread(_serialize, result, params.get("n", 1))
