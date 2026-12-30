"""Outbound policy for hosted and explicitly self-hosted model drivers."""

import asyncio
from copy import copy
from typing import Any, TypeVar
from urllib.parse import urlsplit

import httpx
import httpx2
import requests

from common.ssrf_guard import assert_url_is_safe, pin_dns

_LOCAL_DRIVERS = frozenset({"Builtin", "FunASR", "GPUStack", "LM-Studio", "LocalAI", "MinerU_Local", "ModelScope", "New API", "Ollama", "PaddleOCR_Local", "VLLM", "Xinference"})
_Request = TypeVar("_Request", httpx.Request, httpx2.Request)


def local_driver(provider: str, base_url: str = "") -> bool:
    if provider == "HuggingFace":
        # The OpenAI router uses /v1. TEI and TGI are deployment roots.
        return bool(base_url) and not base_url.rstrip("/").endswith("/v1")
    return provider in _LOCAL_DRIVERS


def configured_endpoint(base_url: str, deployment: str | None) -> bool:
    configured = (deployment or "").strip().rstrip("/")
    return bool(configured) and base_url.strip().rstrip("/") == configured


def _destination(url: str, allow_private: bool) -> tuple[str, str] | None:
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.fragment or parsed.port == 0:
            raise ValueError
        if allow_private:
            return None
        # Credentials in query parameters must not reach diagnostics.
        return assert_url_is_safe(f"{parsed.scheme}://{parsed.netloc}")
    except (OSError, ValueError):
        raise ValueError("Model endpoint is not permitted") from None


def _pinned(request: _Request, allow_private: bool) -> _Request:
    target = _destination(str(request.url), allow_private)
    if target is None:
        return request
    host, address = target
    # Keep the original Host, certificate name and SDK request intact. The
    # transport dials only the checked address, with no environment proxy.
    wire = copy(request)
    # Both httpx versions detach the body stream on copy, even for cached JSON.
    # Forward the original stream without buffering or consuming it here.
    wire.stream = request.stream
    wire.url = request.url.copy_with(host=address)
    wire.extensions = {**request.extensions, "sni_hostname": host}
    return wire


class ModelTransport(httpx.HTTPTransport):
    def __init__(self, *, allow_private: bool = False, **kwargs: Any) -> None:
        self.allow_private = allow_private
        super().__init__(trust_env=False, **kwargs)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return super().handle_request(_pinned(request, self.allow_private))


class AsyncModelTransport(httpx.AsyncHTTPTransport):
    def __init__(self, *, allow_private: bool = False, **kwargs: Any) -> None:
        self.allow_private = allow_private
        super().__init__(trust_env=False, **kwargs)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        checked = await asyncio.to_thread(_pinned, request, self.allow_private)
        return await super().handle_async_request(checked)


class SDKTransport(httpx2.HTTPTransport):
    def __init__(self, *, allow_private: bool = False) -> None:
        self.allow_private = allow_private
        super().__init__(trust_env=False)

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        return super().handle_request(_pinned(request, self.allow_private))


class AsyncSDKTransport(httpx2.AsyncHTTPTransport):
    def __init__(self, *, allow_private: bool = False) -> None:
        self.allow_private = allow_private
        super().__init__(trust_env=False)

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        checked = await asyncio.to_thread(_pinned, request, self.allow_private)
        return await super().handle_async_request(checked)


def sdk_client(provider: str = "", base_url: str = "") -> httpx2.Client:
    from openai import DefaultHttpxClient

    return DefaultHttpxClient(transport=SDKTransport(allow_private=local_driver(provider, base_url)), follow_redirects=False, trust_env=False)


def async_sdk_client(provider: str = "", base_url: str = "") -> httpx2.AsyncClient:
    from openai import DefaultAsyncHttpxClient

    return DefaultAsyncHttpxClient(transport=AsyncSDKTransport(allow_private=local_driver(provider, base_url)), follow_redirects=False, trust_env=False)


class ModelSession(requests.Session):
    """Validate the prepared URL and pin synchronous Requests on this thread."""

    def __init__(self, *, allow_private: bool = False) -> None:
        super().__init__()
        self.trust_env = False
        self.allow_private = allow_private

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        kwargs["allow_redirects"] = False
        kwargs["proxies"] = {}
        target = _destination(request.url or "", self.allow_private)
        if target is None:
            return super().send(request, **kwargs)
        with pin_dns(*target):
            return super().send(request, **kwargs)


def request(method: str, url: str, *, allow_private: bool = False, **kwargs: Any) -> requests.Response:
    with ModelSession(allow_private=allow_private) as session:
        return session.request(method, url, **kwargs)


def post(url: str, **kwargs: Any) -> requests.Response:
    return request("POST", url, **kwargs)


def get(url: str, **kwargs: Any) -> requests.Response:
    return request("GET", url, **kwargs)


def head(url: str, **kwargs: Any) -> requests.Response:
    return request("HEAD", url, **kwargs)
