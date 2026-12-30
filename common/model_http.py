"""Outbound policy for hosted and explicitly self-hosted model drivers."""

import asyncio
import ipaddress
import socket
from copy import copy
from typing import Any, TypeVar
from urllib.parse import urlsplit

import httpx
import httpx2
import psutil
import requests

from common.ssrf_guard import assert_url_is_safe, pin_dns, public_url_pin, resolve_url_addresses

_FAKE_IP_RANGE = ipaddress.IPv4Network("198.18.0.0/15")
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


def _catalog_base(provider: str, base_url: str) -> str:
    """Only the deployment's built-in HTTPS API root can use a local TUN mapping."""
    if not provider:
        return ""
    from common.app_config import get_factory_llm_infos

    endpoint = next((row.get("url") for row in get_factory_llm_infos() if row["name"] == provider), None)
    if not isinstance(endpoint, str) or not endpoint.startswith("https://"):
        return ""
    root = endpoint.rstrip("/")
    if base_url and base_url.rstrip("/") != root:
        return ""
    parsed = urlsplit(root)
    if not parsed.hostname or parsed.netloc != parsed.hostname or parsed.query or parsed.fragment:
        return ""
    # A catalog entry must name a DNS host, never a numeric tunnel address.
    try:
        ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return root
    return ""


def _tun_route(address: str) -> bool:
    """Ask the OS for the route's source address without sending a datagram."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((address, 443))
            source = probe.getsockname()[0]
        if source == address or ipaddress.ip_address(source) not in _FAKE_IP_RANGE:
            return False
        interfaces = psutil.net_if_stats()
        for name, entries in psutil.net_if_addrs().items():
            interface = interfaces.get(name)
            if interface is None or not interface.isup:
                continue
            if any(entry.family == socket.AF_INET and entry.address == source and (entry.ptp or "pointopoint" in interface.flags.split(",")) for entry in entries):
                return True
    except (OSError, ValueError, psutil.Error):
        return False
    return False


def _model_destination(url: str, host_header: str, allow_private: bool, catalog_base: str) -> tuple[str, str] | None:
    if not catalog_base or not url.startswith(catalog_base + "/"):
        return _destination(url, allow_private)
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if parsed.scheme != "https" or parsed.port not in (None, 443) or not host or parsed.username is not None or parsed.fragment or host_header.lower() not in (host, f"{host}:443"):
            raise ValueError
        # Resolve once. Neither a single synthetic answer in a mixed set nor a
        # benchmark address on a normal network is evidence of a TUN mapping.
        answers = tuple(dict.fromkeys(resolve_url_addresses(host)))
        synthetic = all(isinstance(ip, ipaddress.IPv4Address) and ip in _FAKE_IP_RANGE for ip in answers)
        if answers and synthetic and all(_tun_route(str(ip)) for ip in answers):
            return host, str(answers[0])
        return public_url_pin(host, answers)
    except (OSError, ValueError):
        raise ValueError("Model endpoint is not permitted") from None


def _pinned(request: _Request, allow_private: bool, catalog_base: str = "") -> _Request:
    target = _model_destination(str(request.url), request.headers.get("host", ""), allow_private, catalog_base)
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
    def __init__(self, *, allow_private: bool = False, provider: str = "", base_url: str = "", **kwargs: Any) -> None:
        self.allow_private = allow_private
        self.catalog_base = _catalog_base(provider, base_url) if kwargs.get("verify", True) is True and not kwargs.get("proxy") else ""
        super().__init__(trust_env=False, **kwargs)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return super().handle_request(_pinned(request, self.allow_private, self.catalog_base))


class AsyncModelTransport(httpx.AsyncHTTPTransport):
    def __init__(self, *, allow_private: bool = False, provider: str = "", base_url: str = "", **kwargs: Any) -> None:
        self.allow_private = allow_private
        self.catalog_base = _catalog_base(provider, base_url) if kwargs.get("verify", True) is True and not kwargs.get("proxy") else ""
        super().__init__(trust_env=False, **kwargs)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        checked = await asyncio.to_thread(_pinned, request, self.allow_private, self.catalog_base)
        return await super().handle_async_request(checked)


class SDKTransport(httpx2.HTTPTransport):
    def __init__(self, *, allow_private: bool = False, provider: str = "", base_url: str = "") -> None:
        self.allow_private = allow_private
        self.catalog_base = _catalog_base(provider, base_url)
        super().__init__(trust_env=False)

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        return super().handle_request(_pinned(request, self.allow_private, self.catalog_base))


class AsyncSDKTransport(httpx2.AsyncHTTPTransport):
    def __init__(self, *, allow_private: bool = False, provider: str = "", base_url: str = "") -> None:
        self.allow_private = allow_private
        self.catalog_base = _catalog_base(provider, base_url)
        super().__init__(trust_env=False)

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        checked = await asyncio.to_thread(_pinned, request, self.allow_private, self.catalog_base)
        return await super().handle_async_request(checked)


def sdk_client(provider: str = "", base_url: str = "") -> httpx2.Client:
    from openai import DefaultHttpxClient

    return DefaultHttpxClient(transport=SDKTransport(allow_private=local_driver(provider, base_url), provider=provider, base_url=base_url), follow_redirects=False, trust_env=False)


def async_sdk_client(provider: str = "", base_url: str = "") -> httpx2.AsyncClient:
    from openai import DefaultAsyncHttpxClient

    return DefaultAsyncHttpxClient(transport=AsyncSDKTransport(allow_private=local_driver(provider, base_url), provider=provider, base_url=base_url), follow_redirects=False, trust_env=False)


class ModelSession(requests.Session):
    """Validate the prepared URL and pin synchronous Requests on this thread."""

    def __init__(self, *, allow_private: bool = False, provider: str = "", base_url: str = "") -> None:
        super().__init__()
        self.catalog_base = _catalog_base(provider, base_url)
        self.trust_env = False
        self.allow_private = allow_private

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        kwargs["allow_redirects"] = False
        kwargs["proxies"] = {}
        url = request.url or ""
        host = request.headers.get("Host", urlsplit(url).netloc) if self.catalog_base else ""
        target = _model_destination(url, host, self.allow_private, self.catalog_base if kwargs.get("verify", True) is True else "")
        if target is None:
            return super().send(request, **kwargs)
        with pin_dns(*target):
            return super().send(request, **kwargs)


def request(method: str, url: str, *, allow_private: bool = False, provider: str = "", base_url: str = "", **kwargs: Any) -> requests.Response:
    with ModelSession(allow_private=allow_private, provider=provider, base_url=base_url) as session:
        return session.request(method, url, **kwargs)


def post(url: str, **kwargs: Any) -> requests.Response:
    return request("POST", url, **kwargs)


def get(url: str, **kwargs: Any) -> requests.Response:
    return request("GET", url, **kwargs)


def head(url: str, **kwargs: Any) -> requests.Response:
    return request("HEAD", url, **kwargs)
