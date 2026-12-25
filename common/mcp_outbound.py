"""Operator-owned network policy for user-configured MCP servers."""

import ipaddress
import posixpath
import re
from enum import Enum
from typing import Literal, Self
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

_PRIVATE_NETWORKS = tuple(ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))
# The EC2 metadata service has a ULA as well as its IPv4 link-local address.
_INSTANCE_METADATA = ipaddress.IPv6Address("fd00:ec2::254")
_BENCHMARK_NETWORKS = (ipaddress.ip_network("198.18.0.0/15"), ipaddress.ip_network("2001:2::/48"))
_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")


def is_internal(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip != _INSTANCE_METADATA and any(ip in network for network in _PRIVATE_NETWORKS)


def is_benchmark(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return any(ip in network for network in _BENCHMARK_NETWORKS)


def authority(host: str, port: int) -> str:
    """Use the transport's ASCII hostname and effective port, including defaults."""
    if not 1 <= port <= 65535 or "%" in host:
        raise ValueError("Invalid host or port")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if len(host) > 253 or not all(_LABEL.fullmatch(label) for label in host.split(".")):
            raise ValueError("Invalid DNS hostname") from None
        return f"{host}:{port}"
    return f"[{ip}]:{port}" if ip.version == 6 else f"{ip}:{port}"


def service_address(url: str) -> str:
    """Where a request ends up, so that two spellings of one MCP server are equal.

    The scheme, its default port, credentials, the query and the fragment do not
    make it another server.
    """
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("Expected the http or https URL of an MCP server")
    host = parts.hostname.rstrip(".")
    try:
        host = str(ipaddress.ip_address(host))
    except ValueError:
        host = host.encode("idna").decode("ascii").lower()
    port = parts.port if parts.port not in (None, 80, 443) else ""
    return f"{host}:{port}{posixpath.normpath('/' + unquote(parts.path).lstrip('/'))}"


def _parse_target(value: str, *, proxy: bool) -> str:
    parsed = urlsplit("//" + value)
    host = parsed.hostname
    if not host or not parsed.port or authority(host, parsed.port) != value.lower():
        raise ValueError("Expected an exact ASCII host:port or [IPv6]:port")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if host == "localhost" or host.endswith(".localhost") or re.fullmatch(r"(?:0x[a-f0-9]+|[0-9]+)(?:\.(?:0x[a-f0-9]+|[0-9]+))*", host):
            raise ValueError("Localhost and non-canonical numeric targets are not allowed")
        if proxy and ("." not in host or host.endswith((".local", ".internal"))):
            raise ValueError("Proxy targets require a public DNS name")
    else:
        if proxy or not is_internal(ip):
            raise ValueError("Only private IP literals in allowed_addresses are supported")
    return value.lower()


class McpOutboundConfig(BaseModel):
    """Exact targets only. Never take a proxy or an exception from a tenant."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    mode: Literal["direct", "trusted_proxy", "restricted"] = "direct"
    proxy_url: str | None = None
    proxy_targets: tuple[str, ...] = ()
    allowed_addresses: tuple[str, ...] = ()

    @field_validator("proxy_url")
    @classmethod
    def _proxy_endpoint(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or not parsed.port or value.lower() != f"{parsed.scheme}://{authority(parsed.hostname, parsed.port)}":
            raise ValueError("Expected an HTTP(S) proxy origin with an explicit port and no credentials, path, query or fragment")
        return value

    @field_validator("allowed_addresses")
    @classmethod
    def _private_targets(cls, entries: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_parse_target(entry, proxy=False) for entry in entries)

    @field_validator("proxy_targets")
    @classmethod
    def _proxy_targets(cls, entries: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_parse_target(entry, proxy=True) for entry in entries)

    @model_validator(mode="after")
    def _consistent_policy(self) -> Self:
        if self.mode == "trusted_proxy":
            if not self.proxy_url or not self.proxy_targets:
                raise ValueError("trusted_proxy requires proxy_url and explicit proxy_targets")
        elif self.proxy_url is not None or self.proxy_targets:
            raise ValueError("Proxy settings require trusted_proxy mode")
        if set(self.proxy_targets).intersection(self.allowed_addresses):
            raise ValueError("A destination cannot be both proxied and direct")
        if self.mode == "restricted" and not self.allowed_addresses:
            raise ValueError("restricted requires explicit allowed_addresses")
        return self


class MCPFailure(Enum):
    """Stable codes and safe messages. No server URL, DNS answer or SDK error."""

    MCP_INVALID_URL = "Invalid MCP URL. Use an HTTP(S) endpoint without embedded credentials."
    MCP_DNS_FAILED = "MCP hostname resolution failed. Check the server hostname and backend DNS."
    MCP_NON_PUBLIC = "MCP destination blocked. A non-public address is not permitted by the outbound policy."
    MCP_FAKE_IP = "MCP destination blocked. DNS returned a benchmark address. Check for Fake-IP mode or configure a trusted proxy."
    MCP_POLICY_DENIED = "MCP destination blocked. Check the outbound policy for this host, port and protocol."
    MCP_PROXY_FAILED = "MCP proxy connection failed. Check the trusted proxy and its destination policy."
    MCP_UNAUTHORIZED = "MCP authentication failed (HTTP 401). Check the server credentials."
    MCP_FORBIDDEN = "MCP access was denied (HTTP 403). Check server permissions."
    MCP_ENDPOINT_GONE = "The MCP endpoint is no longer available (HTTP 410). Check the server URL."
    MCP_PRECONDITION_FAILED = "The MCP server rejected the request (HTTP 412). Check the remote service and session."
    MCP_TIMEOUT = "MCP connection or tool discovery timed out."
    MCP_CONNECTION_FAILED = "MCP connection or tool discovery failed. Check the endpoint, protocol and authentication."


class MCPDestinationError(ValueError):
    def __init__(self, reason: MCPFailure) -> None:
        self.reason = reason
        super().__init__(reason.value)
