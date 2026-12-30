#
# Copyright 2025 The InfiniFlow Authors. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
"""Shared SSRF validation and DNS-pinning helpers."""

import ipaddress
import logging
import socket
import threading
from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager
from typing import Any, cast
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_DEFAULT_ALLOWED_SCHEMES = frozenset({"http", "https"})
_NAT64_WELL_KNOWN_PREFIX = ipaddress.ip_network("64:ff9b::/96")
_LOCAL_DNS_PINS = threading.local()
_GLOBAL_DNS_PINS: dict[str, str] = {}
_GLOBAL_PIN_LOCK = threading.Lock()
_ORIGINAL_GETADDRINFO = socket.getaddrinfo


def _pinned_addrinfo(ip: str, port: str | int | None) -> list[tuple[int, int, int, str, tuple[str, int]]]:
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, int(port or 0)))]


def _getaddrinfo_with_pins(
    host: str | bytes | None,
    port: str | int | None,
    *args: Any,
    **kwargs: Any,
) -> list[Any]:
    if isinstance(host, str):
        local_pins: dict[str, str] = getattr(_LOCAL_DNS_PINS, "dns_pins", {})
        if host in local_pins:
            return _pinned_addrinfo(local_pins[host], port)

        with _GLOBAL_PIN_LOCK:
            global_ip = _GLOBAL_DNS_PINS.get(host)
        if global_ip is not None:
            return _pinned_addrinfo(global_ip, port)

    return _ORIGINAL_GETADDRINFO(host, port, *args, **kwargs)


# requests/urllib3 ultimately resolve through this function. Pins are inactive
# unless a caller enters one of the context managers below.
socket.getaddrinfo = cast(Any, _getaddrinfo_with_pins)


@contextmanager
def pin_dns(hostname: str, ip: str) -> Iterator[None]:
    """Pin a hostname to a validated IP for synchronous work in this thread."""
    pins: dict[str, str] = _LOCAL_DNS_PINS.__dict__.setdefault("dns_pins", {})
    previous = pins.get(hostname)
    pins[hostname] = ip
    try:
        yield
    finally:
        if previous is None:
            pins.pop(hostname, None)
        else:
            pins[hostname] = previous


@contextmanager
def pin_dns_global(hostname: str, ip: str) -> Iterator[None]:
    """Pin a hostname across threads for crawlers that resolve in executors."""
    with _GLOBAL_PIN_LOCK:
        previous = _GLOBAL_DNS_PINS.get(hostname)
        _GLOBAL_DNS_PINS[hostname] = ip
    try:
        yield
    finally:
        with _GLOBAL_PIN_LOCK:
            if previous is None:
                _GLOBAL_DNS_PINS.pop(hostname, None)
            else:
                _GLOBAL_DNS_PINS[hostname] = previous


def _effective_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Check the IPv4 target carried by mapped, NAT64 or compatible IPv6."""
    if not isinstance(ip, ipaddress.IPv6Address):
        return ip
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip in _NAT64_WELL_KNOWN_PREFIX:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if ip.packed[:12] == b"\x00" * 12:
        return ipaddress.IPv4Address(ip.packed[12:])
    return ip


def _safe_url_label(url: str) -> str:
    """Return a log-safe scheme/host label without credentials, path, or query."""
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname or "(missing)"
        port = f":{parsed.port}" if parsed.port is not None else ""
        return f"{parsed.scheme or '(missing)'}://{hostname}{port}"
    except ValueError:
        return "(invalid URL)"


_DEV_DATABASE_NETWORKS = tuple(ipaddress.ip_network(block) for block in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7"))


def assert_host_is_safe(host: str, *, allow_private_database: bool = False) -> str:
    """Return a validated numeric pin for raw database connections.

    Only the development connection probe can opt in to additional local
    addresses. Validate every answer and never grant a URL or SQL tool opt-in.
    """
    if not host or host != host.strip() or any(char in host for char in "/\\@;{}?#%") or any(char.isspace() or ord(char) < 32 for char in host):
        raise ValueError("Invalid database host.")
    try:
        addresses = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as error:
        raise ValueError("Could not resolve database host.") from error
    pin = None
    for _family, _type, _proto, _canonname, sockaddr in addresses:
        address = ipaddress.ip_address(sockaddr[0])
        effective = _effective_ip(address)
        # Do not allow translation prefixes or mapped addresses to smuggle
        # non-public targets through the development exception.
        local = allow_private_database and any(address in network for network in _DEV_DATABASE_NETWORKS)
        if str(effective) in {"fd00:ec2::254", "168.63.129.16"} or effective.is_multicast or (not effective.is_global and not local):
            raise ValueError("Database host must resolve only to public addresses.")
        if pin is None:
            pin = str(address)
    if pin is None:
        raise ValueError("Database host resolved to no addresses.")
    return pin


class DNSResolutionError(ValueError):
    """No addresses available for an outbound URL."""


class NonPublicAddressError(ValueError):
    def __init__(self, address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
        self.address = _effective_ip(address)
        super().__init__(f"URL resolves to a non-public address ({address}), which is not allowed.")


def resolve_url_addresses(hostname: str) -> Iterator[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve addresses without granting access. Callers must check every answer."""
    try:
        addr_infos = socket.getaddrinfo(hostname, None)
    except OSError as exc:
        logger.warning("SSRF guard could not resolve hostname=%r", hostname)
        raise DNSResolutionError(f"Could not resolve hostname {hostname!r}.") from exc

    if not addr_infos:
        logger.warning("SSRF guard blocked URL: hostname=%r resolved to no addresses", hostname)
        raise DNSResolutionError(f"Hostname {hostname!r} resolved to no addresses.")
    for _family, _type, _proto, _canonname, sockaddr in addr_infos:
        raw_address = sockaddr[0]
        if not isinstance(raw_address, str):
            raise ValueError("Hostname resolved to an unsupported address type.")
        yield ipaddress.ip_address(raw_address.split("%", maxsplit=1)[0])


def assert_url_is_safe(
    url: str,
    *,
    allowed_schemes: Collection[str] = _DEFAULT_ALLOWED_SCHEMES,
) -> tuple[str, str]:
    """Validate an outbound URL and return its hostname and first public IP.

    Every DNS answer must be globally routable. Returning the resolved IP lets
    the caller pin the subsequent connection and close the DNS-rebinding gap.
    """
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
    except ValueError as exc:
        logger.warning("SSRF guard blocked malformed URL: url=%s", _safe_url_label(url))
        raise ValueError("URL is malformed.") from exc

    normalized_schemes = frozenset(scheme.lower() for scheme in allowed_schemes)
    if parsed.scheme.lower() not in normalized_schemes:
        logger.warning(
            "SSRF guard blocked URL scheme: scheme=%r url=%s",
            parsed.scheme,
            _safe_url_label(url),
        )
        raise ValueError(f"Disallowed URL scheme: {parsed.scheme!r}. Only {sorted(normalized_schemes)} are allowed.")
    if not hostname:
        logger.warning("SSRF guard blocked URL with missing host: url=%s", _safe_url_label(url))
        raise ValueError("URL is missing a host.")

    return public_url_pin(hostname, resolve_url_addresses(hostname))


def public_url_pin(hostname: str, addresses: Iterable[ipaddress.IPv4Address | ipaddress.IPv6Address]) -> tuple[str, str]:
    """Check every answer from one lookup and pin the first public address."""
    resolved_ip: str | None = None
    for raw_ip in addresses:
        effective = _effective_ip(raw_ip)
        if not effective.is_global or effective.is_multicast or str(effective) == "168.63.129.16":
            logger.warning(
                "SSRF guard blocked URL: hostname=%r resolved to non-public address=%s",
                hostname,
                raw_ip,
            )
            raise NonPublicAddressError(raw_ip)
        if resolved_ip is None:
            resolved_ip = str(raw_ip)

    if resolved_ip is None:
        logger.warning("SSRF guard blocked URL: hostname=%r resolved to no addresses", hostname)
        raise DNSResolutionError(f"Hostname {hostname!r} resolved to no addresses.")

    return hostname, resolved_ip
