"""Opt-in access to loopback model servers owned by one test."""

import errno
import ipaddress
from collections.abc import Callable, Iterator
from http.server import HTTPServer
from threading import Lock
from typing import Any
from urllib.parse import urlsplit

import pytest


def admit_model(patch: Callable[[Any, str, Any], None], url: str) -> None:
    """Let this process reach one model server that its test runs in a process of its own.

    ``owned_model_http`` only sees servers bound in the process of the test.
    """
    from common import model_http

    owned = urlsplit(url)
    if owned.scheme != "http" or owned.hostname != "127.0.0.1" or not owned.port or owned.username is not None:
        raise ValueError("A model fixture must use an exact loopback URL")
    resolve = model_http._destination

    def destination(target: str, allow_private: bool) -> tuple[str, str] | None:
        parsed = urlsplit(target)
        return resolve(target, allow_private or (parsed.scheme, parsed.hostname, parsed.port) == (owned.scheme, owned.hostname, owned.port))

    patch(model_http, "_destination", destination)


@pytest.fixture
def owned_model_http(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from common import model_http
    from common.config_utils import CONFIGS

    # OrbStack can forward a published container port without owning a host
    # socket. Avoid shadowing the scratch services even if bind() would work.
    def address(host: str, port: int) -> tuple[str, int]:
        return ("127.0.0.1" if host == "localhost" else host, port)

    pg = CONFIGS["postgresql"]
    reserved = {address(pg["host"], int(pg["port"]))}
    for name in ("redis", "minio"):
        configured = CONFIGS.get(name, {}).get("host", "")
        if configured:
            endpoint = urlsplit(configured if "://" in configured else "//" + configured)
            if endpoint.hostname and endpoint.port:
                reserved.add(address(endpoint.hostname, endpoint.port))

    resolve = model_http._destination
    bind, close = HTTPServer.server_bind, HTTPServer.server_close
    owned: dict[tuple[str, int], HTTPServer] = {}
    mutex = Lock()

    def bound(server: HTTPServer) -> None:
        if address(*server.server_address[:2]) in reserved:
            raise OSError(errno.EADDRINUSE, "Port reserved by an integration service")
        bind(server)
        host, port = server.server_address[:2]
        if ipaddress.ip_address(host).is_loopback:
            with mutex:
                owned[(host, port)] = server

    def closed(server: HTTPServer) -> None:
        key = server.server_address[:2]
        with mutex:
            if owned.get(key) is server:
                del owned[key]
        close(server)

    def destination(url: str, allow_private: bool) -> tuple[str, str] | None:
        parsed = urlsplit(url)
        with mutex:
            local = (parsed.hostname, parsed.port) in owned
        return resolve(url, allow_private or local)

    monkeypatch.setattr(HTTPServer, "server_bind", bound)
    monkeypatch.setattr(HTTPServer, "server_close", closed)
    monkeypatch.setattr(model_http, "_destination", destination)
    yield
    assert not owned, "model HTTP fixture listener survived test"
