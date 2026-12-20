"""Bounded, single-attempt image requests. Keys, URLs and response bodies stay inside the transport."""

import asyncio
import json
import re
from io import BytesIO
from typing import Any

import httpx
from PIL import Image

from common import kling

from .contract import DEFAULT_BASES, MODELS, GeneratedImage, ImageProviderError, ImageQuotaError, ImageRefusedError, ImageRequestError, image_mime_type

MAX_RESULT_BYTES = 128 * 1024 * 1024
MAX_JSON_BYTES = 2 * 1024 * 1024
# Restrict destinations supplied by a remote response independently from the configured origin.
# BFL selects a regional API after accepting a job. Only that API may receive x-key.
_BFL_API = re.compile(r"api(?:\.(?:eu|us|isr)[0-9]{0,2})?\.bfl\.ai")
_BFL_DELIVERY = re.compile(r"delivery(?:[.-](?:eu|us|isr|prod)[0-9]{0,2})?\.bfl\.ai")
# https://help.aliyun.com/zh/model-studio/text-to-image-api-reference
# A bucket must also match its region. Never trust arbitrary OSS tenants.
_WAN_REGIONS = {
    "bj": "cn-beijing",
    "hz": "cn-hangzhou",
    "sh": "cn-shanghai",
    "wlcb": "cn-wulanchabu",
    "zjk": "cn-zhangjiakou",
    "sz": "cn-shenzhen",
    "hy": "cn-heyuan",
    "cd": "cn-chengdu",
    "gz": "cn-guangzhou",
    "wlcb-acdr-1": "cn-wulanchabu-acdr-1",
    "sg": "ap-southeast-1",
}
_WAN_DELIVERY = re.compile("|".join(re.escape(f"dashscope-result-{bucket}.oss-{location}.aliyuncs.com") for bucket, region in _WAN_REGIONS.items() for location in (region, "accelerate")))
_SUFFIXES = {
    "Gemini": ("/v1beta/openai", "/v1beta", "/v1"),
    "BFL": ("/v1",),
    "Tongyi-Qianwen": ("/compatible-mode/v1", "/api/v1", "/v1"),
}
_PATHS = {
    "Gemini": f"/v1beta/models/{MODELS['Gemini']}:generateContent",
    "BFL": f"/v1/{MODELS['BFL']}",
    "Tongyi-Qianwen": "/api/v1/services/aigc/multimodal-generation/generation",
}


def endpoint(provider: str, base_url: str | None) -> str:
    """Preserve an administrator's workspace or proxy prefix, replacing a known API root only."""
    if provider not in MODELS:
        raise ImageRequestError("Unsupported image provider.")
    base = (base_url or DEFAULT_BASES[provider]).rstrip("/")
    if provider == "Kling":
        if base != kling.BASE:
            raise ImageRequestError("Kling requires the official Beijing endpoint.")
        return base + kling.IMAGE_PATH
    try:
        url = httpx.URL(base)
    except httpx.InvalidURL:
        raise ImageRequestError("Invalid provider address.") from None
    if url.scheme not in ("http", "https") or not url.host or url.userinfo or url.fragment or url.query:
        raise ImageRequestError("Invalid provider address.")
    if base.endswith(_PATHS[provider]):
        return base
    for suffix in _SUFFIXES[provider]:
        if base.endswith(suffix):
            base = base.removesuffix(suffix)
            break
    return base + _PATHS[provider]


def _trusted_url(value: object, hosts: re.Pattern[str]) -> httpx.URL:
    if not isinstance(value, str) or len(value) > 8192 or not value.startswith("https://") or "\\" in value:
        raise ImageProviderError()
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        raise ImageProviderError() from None
    if url.userinfo or url.fragment or url.port is not None or not hosts.fullmatch(url.host):
        raise ImageProviderError()
    return url


def poll_target(value: object) -> httpx.URL:
    url = _trusted_url(value, _BFL_API)
    if url.raw_path.split(b"?", 1)[0] != b"/v1/get_result" or len(url.params.get_list("id")) != 1 or not re.fullmatch(r"[\w-]{1,128}", url.params["id"], re.ASCII):
        raise ImageProviderError()
    return url


def flux_operation_id(polling_url: str) -> str:
    """Keep only BFL's assigned region and job ID. Extra query parameters are not persisted."""
    url = poll_target(polling_url)
    return f"{url.host}:{url.params['id']}"


def flux_polling_url(operation_id: str) -> str:
    """Revalidate persisted host and ID before attaching credentials to a GET."""
    host, _, job = operation_id.partition(":")
    url = f"https://{host}/v1/get_result?id={job}"
    if flux_operation_id(url) != operation_id:
        raise ImageProviderError()
    return url


async def _read(client: httpx.AsyncClient, request: httpx.Request, limit: int) -> tuple[int, bytes]:
    # Direct Request plus auth=None avoids forwarding client-level headers, cookies or auth to signed downloads.
    request.headers["Accept-Encoding"] = "identity"
    try:
        response = await client.send(request, auth=None, stream=True, follow_redirects=False)
        try:
            if response.is_redirect or response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ImageProviderError()
            if not response.is_success:
                limit = min(limit, 65536)
            length = response.headers.get("content-length")
            if length is not None and (not length.isdecimal() or len(length) > 12 or int(length) > limit):
                raise ImageProviderError()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > limit:
                    raise ImageProviderError()
                data.extend(chunk)
            return response.status_code, bytes(data)
        finally:
            await response.aclose()
    except (httpx.TimeoutException, TimeoutError):
        raise ImageProviderError(504) from None
    except (httpx.HTTPError, httpx.InvalidURL):
        raise ImageProviderError() from None


async def call(client: httpx.AsyncClient, url: str | httpx.URL, headers: dict[str, str], body: dict[str, Any] | None = None, *, limit: int = MAX_JSON_BYTES) -> dict[str, Any]:
    if body is None:
        request = httpx.Request("GET", url, headers=headers)
    else:
        request = await asyncio.to_thread(httpx.Request, "POST", url, headers=headers, json=body)
    status, data = await _read(client, request, limit)
    error = status if 400 <= status <= 599 else 502
    try:
        payload = await asyncio.to_thread(json.loads, data) if len(data) > 1024 * 1024 else json.loads(data)
    except (ValueError, RecursionError):
        raise ImageProviderError(error) from None
    if not isinstance(payload, dict):
        raise ImageProviderError(error)
    code = payload.get("code")
    if url == kling.BASE + kling.IMAGE_PATH:
        if status == 429 and code in kling.QUOTA_CODES:
            raise ImageQuotaError(429)
        if code == 1301:
            raise ImageRefusedError("Image request blocked by the provider.")
    if code in ("DataInspectionFailed", "InputDataInspectionFailed", "OutputDataInspectionFailed", "ContentFilter"):
        stage = "input" if code.startswith("Input") else "output" if code.startswith("Output") else None
        raise ImageRefusedError("Image request blocked by the provider.", stage)
    if status in (400, 422) or code in ("InvalidParameter", "InvalidParameterValue"):
        raise ImageRequestError("The provider rejected the image parameters or input.")
    if status >= 300 or payload.get("error") or code:
        raise ImageProviderError(error)
    return payload


def raster(data: bytes) -> GeneratedImage:
    mime = image_mime_type(data)
    if mime is None or len(data) > MAX_RESULT_BYTES:
        raise ImageProviderError()
    try:
        with Image.open(BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as image:
            if image.width * image.height > 8192**2 or getattr(image, "is_animated", False):
                raise ImageProviderError()
            size = f"{image.width}x{image.height}"
            image.verify()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        raise ImageProviderError() from None
    return GeneratedImage(data, mime, {"size": size})


async def download(client: httpx.AsyncClient, provider: str, value: object, limit: int = MAX_RESULT_BYTES) -> GeneratedImage:
    hosts = {"Kling": kling.DELIVERY_HOST, "BFL": _BFL_DELIVERY, "Tongyi-Qianwen": _WAN_DELIVERY}
    url = _trusted_url(value, hosts[provider])
    status, data = await _read(client, httpx.Request("GET", url), limit)
    if status != 200:
        raise ImageProviderError()
    return await asyncio.to_thread(raster, data)
