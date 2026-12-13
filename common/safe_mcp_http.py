"""Request-local destination checks for user-configured MCP HTTP transports."""

import asyncio
import ipaddress
from typing import Any
from urllib.parse import urlsplit

import httpx2

from common.app_config import get_app_config
from common.mcp_outbound import MCPDestinationError, MCPFailure, McpOutboundConfig, authority, is_benchmark, is_internal
from common.ssrf_guard import DNSResolutionError, NonPublicAddressError, assert_url_is_safe, resolve_url_addresses


def _target(url: httpx2.URL) -> str:
    if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.fragment:
        raise MCPDestinationError(MCPFailure.MCP_INVALID_URL)
    port = url.port if url.port is not None else (443 if url.scheme == "https" else 80)
    try:
        return authority(url.raw_host.decode("ascii"), port)
    except ValueError:
        raise MCPDestinationError(MCPFailure.MCP_INVALID_URL) from None


def _pin_destination(url: httpx2.URL, private: bool) -> tuple[str, str]:
    host = url.raw_host.decode("ascii")
    try:
        if not private:
            return assert_url_is_safe(str(url))
        # Only an exact operator exception reaches this branch. Reject mixed
        # answers, loopback, metadata, synthetic ranges and transition addresses.
        answers = list(resolve_url_addresses(host))
        for address in answers:
            if not is_internal(address):
                raise NonPublicAddressError(address)
        return host, str(answers[0])
    except DNSResolutionError:
        raise MCPDestinationError(MCPFailure.MCP_DNS_FAILED) from None
    except NonPublicAddressError as error:
        if is_benchmark(error.address) and not _is_ip_literal(host):
            raise MCPDestinationError(MCPFailure.MCP_FAKE_IP) from None
        raise MCPDestinationError(MCPFailure.MCP_NON_PUBLIC) from None


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


async def _destination(url: httpx2.URL, policy: McpOutboundConfig) -> tuple[str, str] | None:
    """None means an exact HTTPS target whose DNS belongs to the trusted proxy."""
    target = _target(url)
    if target in policy.allowed_addresses:
        return await asyncio.to_thread(_pin_destination, url, True)
    if policy.mode == "direct":
        return await asyncio.to_thread(_pin_destination, url, False)
    if policy.mode == "trusted_proxy" and url.scheme == "https" and target in policy.proxy_targets:
        return None
    raise MCPDestinationError(MCPFailure.MCP_POLICY_DENIED)


async def validate_mcp_url(url: Any) -> None:
    try:
        if not isinstance(url, str) or not url or url != url.strip() or "\\" in url or any(ord(char) < 32 for char in url):
            raise MCPDestinationError(MCPFailure.MCP_INVALID_URL)
        parsed = urlsplit(url)
        if "@" in parsed.netloc or parsed.netloc.endswith(":") or "#" in url:
            raise MCPDestinationError(MCPFailure.MCP_INVALID_URL)
        await _destination(httpx2.URL(url), get_app_config().mcp_outbound)
    except MCPDestinationError:
        raise
    except (httpx2.InvalidURL, ValueError, TypeError):
        raise MCPDestinationError(MCPFailure.MCP_INVALID_URL) from None


class PublicMCPTransport(httpx2.AsyncBaseTransport):
    """One client per server. Check every HTTP hop, including SSE message URLs."""

    def __init__(self) -> None:
        self._policy = get_app_config().mcp_outbound
        self._transport = httpx2.AsyncHTTPTransport(trust_env=False, retries=0)
        self._proxy = httpx2.AsyncHTTPTransport(proxy=self._policy.proxy_url, trust_env=False, retries=0) if self._policy.mode == "trusted_proxy" else None
        self._origin: tuple[str, str] | None = None

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        original = request.url
        if self._policy.allowed_addresses or self._proxy is not None:
            # No redirect or SSE endpoint can borrow another origin's grant.
            origin = (original.scheme, _target(original))
            if self._origin is None:
                self._origin = origin
            elif self._origin != origin:
                raise MCPDestinationError(MCPFailure.MCP_POLICY_DENIED)
        destination = await _destination(original, self._policy)
        headers = request.headers.copy()
        headers["Host"] = original.netloc.decode("ascii")
        for name in ("Proxy-Authorization", "Proxy-Connection"):
            headers.pop(name, None)
        if destination is None:
            if self._proxy is None:
                raise MCPDestinationError(MCPFailure.MCP_POLICY_DENIED)
            # CONNECT the original hostname. Never fall back to a local lookup
            # or a direct connection on proxy failure.
            proxied = httpx2.Request(request.method, original, headers=headers, stream=request.stream, extensions=request.extensions)
            try:
                return await self._proxy.handle_async_request(proxied)
            except (httpx2.ProxyError, httpx2.ConnectError, httpx2.ConnectTimeout):
                raise MCPDestinationError(MCPFailure.MCP_PROXY_FAILED) from None
        hostname, ip = destination
        pinned = httpx2.Request(request.method, original.copy_with(host=ip), headers=headers, stream=request.stream, extensions={**request.extensions, "sni_hostname": hostname})
        return await self._transport.handle_async_request(pinned)

    async def aclose(self) -> None:
        try:
            await self._transport.aclose()
        finally:
            if self._proxy is not None:
                await self._proxy.aclose()


def create_public_mcp_http_client(headers: dict[str, str] | None = None, timeout: httpx2.Timeout | None = None, auth: httpx2.Auth | None = None) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(headers=headers, timeout=timeout or httpx2.Timeout(30, read=300), auth=auth, follow_redirects=True, trust_env=False, transport=PublicMCPTransport())
