"""Operator-only MCP routing and client-visible failures, without external peers."""

import asyncio
import socket
import sys
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx2
import pytest
from pydantic import ValidationError

from api.db.services.mcp_server_service import MCPServerService
from api.db.services.user_service import TenantService
from api.utils import api_utils
from common import app_config, config_utils, safe_mcp_http, ssrf_guard
from common.constants import RetCode
from common.mcp_outbound import MCPDestinationError, MCPFailure, McpOutboundConfig

PROXY = {"mode": "trusted_proxy", "proxy_url": "http://127.0.0.1:3128", "proxy_targets": ["Mcp.Example:443"]}


def _policy(monkeypatch: pytest.MonkeyPatch, **values: Any) -> None:
    policy = McpOutboundConfig.model_validate(values)
    monkeypatch.setattr(safe_mcp_http, "get_app_config", lambda: SimpleNamespace(mcp_outbound=policy))


def _dns(monkeypatch: pytest.MonkeyPatch, *ips: str) -> None:
    def resolve(*_args: Any, **_kwargs: Any) -> list[Any]:
        if not ips:
            raise socket.gaierror("sensitive DNS detail")
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in ips]

    monkeypatch.setattr(ssrf_guard, "_ORIGINAL_GETADDRINFO", resolve)


def test_env_config_is_explicit_and_malformed_proxy_does_not_leak(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_utils, "load_yaml_conf", lambda _path: {})
    monkeypatch.setenv("HTTPS_PROXY", "http://ambient:3128")
    assert app_config.load_app_config().mcp_outbound == McpOutboundConfig()
    monkeypatch.setenv("MULTIRAG_MCP_OUTBOUND__MODE", "trusted_proxy")
    monkeypatch.setenv("MULTIRAG_MCP_OUTBOUND__PROXY_TARGETS", '["mcp.example:443"]')
    monkeypatch.setenv("MULTIRAG_MCP_OUTBOUND__PROXY_URL", "http://user:secret@proxy:3128")
    with pytest.raises(app_config.AppConfigError) as error:
        app_config.load_app_config()
    assert "secret" not in str(error.value)
    monkeypatch.setenv("MULTIRAG_MCP_OUTBOUND__PROXY_URL", "http://127.0.0.1:3128")
    assert app_config.load_app_config().mcp_outbound == McpOutboundConfig.model_validate(PROXY)


@pytest.mark.parametrize(
    "entry",
    [
        "*",
        "*.office:443",
        "office",
        "office:0",
        "office:65536",
        "127.0.0.1:80",
        "[::1]:80",
        "localhost:80",
        "0x7f000001:80",
        "169.254.169.254:80",
        "[fd00:ec2::254]:80",
        "198.18.1.1:80",
        "https://office:80",
        "office:80/path",
        "10.0.0.0/8:443",
        "u@office:80",
    ],
)
def test_operator_grants_are_exact(entry: str) -> None:
    for values in ({"allowed_addresses": [entry]}, {**PROXY, "proxy_targets": [entry]}):
        with pytest.raises(ValidationError):
            McpOutboundConfig.model_validate(values)


@pytest.mark.parametrize(
    "values",
    [
        {"mode": "restricted"},
        {"mode": "trusted_proxy"},
        {**PROXY, "proxy_url": "socks://proxy:8080"},
        {**PROXY, "proxy_targets": []},
        {**PROXY, "allowed_addresses": ["mcp.example:443"]},
        {"proxy_url": "http://proxy:8080"},
        {"allow_any_host": True},
    ],
)
def test_ambiguous_policy_is_rejected(values: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        McpOutboundConfig.model_validate(values)


@pytest.mark.parametrize(
    ("url", "ips", "code"),
    [
        ("https://user:secret@mcp.example/mcp", (), "MCP_INVALID_URL"),
        ("https://mcp.example:bad/mcp", (), "MCP_INVALID_URL"),
        ("https://mcp.example/mcp", (), "MCP_DNS_FAILED"),
        ("https://mcp.example/mcp", ("8.8.8.8", "192.168.10.2"), "MCP_NON_PUBLIC"),
        ("https://mcp.example/mcp", ("198.18.1.208",), "MCP_FAKE_IP"),
        ("https://mcp.example/mcp", ("2001:2::1c5",), "MCP_FAKE_IP"),
        ("https://198.18.1.208/mcp", ("198.18.1.208",), "MCP_NON_PUBLIC"),
    ],
)
def test_preview_classifies_without_echoing_inputs(client: Any, monkeypatch: pytest.MonkeyPatch, url: str, ips: tuple[str, ...], code: str) -> None:
    _policy(monkeypatch)
    _dns(monkeypatch, *ips)
    probe = Mock()
    monkeypatch.setattr(sys.modules["api.apps.restful_apis.mcp"], "MCPToolCallSession", probe)
    response = client.post("/api/v1/mcp/servers/preview/test", json={"server_type": "sse", "url": url + "?token=secret", "headers": {"Authorization": "Bearer secret"}})
    assert response.status_code == 200
    assert response.json() == {"retcode": int(RetCode.DATA_ERROR), "error_code": code, "retmsg": MCPFailure[code].value}
    assert "secret" not in response.text
    probe.assert_not_called()


@pytest.mark.parametrize("ip", ["127.0.0.1", "::1", "fd00:ec2::254", "169.254.169.254", "::ffff:127.0.0.1", "64:ff9b::a9fe:a9fe", "8.8.8.8", "198.18.1.1", "2001:2::1"])
async def test_private_grant_rejects_mixed_or_reserved_answers(monkeypatch: pytest.MonkeyPatch, ip: str) -> None:
    _policy(monkeypatch, allowed_addresses=["office.example:443"])
    _dns(monkeypatch, "192.168.1.3", ip)
    with pytest.raises(MCPDestinationError):
        await safe_mcp_http.validate_mcp_url("https://office.example/mcp")


async def test_private_grant_is_pinned_and_cannot_be_borrowed_by_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    _policy(monkeypatch, allowed_addresses=["Office.Example:8443", "[fd00::3]:8080"])
    _dns(monkeypatch, "10.1.2.3")
    for url in ["https://office.example/mcp", "https://other.example:8443/mcp", "https://10.1.2.3:8443/mcp"]:
        with pytest.raises(MCPDestinationError):
            await safe_mcp_http.validate_mcp_url(url)
    calls = []

    async def send(request: httpx2.Request) -> httpx2.Response:
        calls.append((request.url.host, request.headers["host"], request.extensions["sni_hostname"]))
        return httpx2.Response(307, headers={"location": "http://[fd00::3]:8080/mcp"})

    transport = safe_mcp_http.PublicMCPTransport()
    monkeypatch.setattr(transport._transport, "handle_async_request", send)
    async with httpx2.AsyncClient(transport=transport, follow_redirects=True) as client:
        with pytest.raises(MCPDestinationError) as failure:
            await client.get("https://office.example:8443/mcp")
    assert failure.value.reason == MCPFailure.MCP_POLICY_DENIED
    assert calls == [("10.1.2.3", "office.example:8443", "office.example")]
    _policy(monkeypatch, mode="restricted", allowed_addresses=["[fd00::3]:8080"])
    _dns(monkeypatch, "fd00::3")
    await safe_mcp_http.validate_mcp_url("http://[fd00::3]:8080/")
    _dns(monkeypatch, "8.8.8.8")
    with pytest.raises(MCPDestinationError):
        await safe_mcp_http.validate_mcp_url("https://other.example/")


async def test_trusted_proxy_only_for_exact_https_target_without_local_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    _policy(monkeypatch, **PROXY)
    monkeypatch.setattr(ssrf_guard, "_ORIGINAL_GETADDRINFO", lambda *_a, **_kw: pytest.fail("unexpected local DNS"))
    for url in ["https://mcp.example.evil.test", "https://mcp.example:444", "http://mcp.example:443", "https://127.0.0.1", "https://mcp.example@evil.test", "https://mcp.example./"]:
        with pytest.raises(MCPDestinationError):
            await safe_mcp_http.validate_mcp_url(url)
    await safe_mcp_http.validate_mcp_url("https://mcp.example/mcp")
    transport = safe_mcp_http.PublicMCPTransport()
    seen = []

    async def send(request: httpx2.Request) -> httpx2.Response:
        seen.append(str(request.url))
        assert request.headers["host"] == "mcp.example" and "proxy-authorization" not in request.headers
        return httpx2.Response(307, headers={"location": "https://elsewhere.example/"})

    assert transport._proxy is not None
    monkeypatch.setattr(transport._proxy, "handle_async_request", send)
    async with httpx2.AsyncClient(transport=transport, follow_redirects=True) as client:
        with pytest.raises(MCPDestinationError):
            await client.get("https://mcp.example/mcp", headers={"Host": "other", "Proxy-Authorization": "untrusted"})
    assert seen == ["https://mcp.example/mcp"]


@pytest.fixture
async def denied_proxy(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[bytes]]:
    received: list[bytes] = []

    async def deny(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        received.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(deny, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        _policy(monkeypatch, **{**PROXY, "proxy_url": f"http://127.0.0.1:{port}"})
        monkeypatch.setattr(safe_mcp_http, "assert_url_is_safe", lambda *_: pytest.fail("direct fallback"))
        yield received


async def test_real_connect_denial_does_not_fall_back_to_direct(denied_proxy: list[bytes]) -> None:
    async with safe_mcp_http.create_public_mcp_http_client() as client:
        with pytest.raises(MCPDestinationError) as failure:
            await client.get("https://mcp.example/private?token=secret", headers={"Authorization": "Bearer secret"})
    assert failure.value.reason == MCPFailure.MCP_PROXY_FAILED
    assert len(denied_proxy) == 1 and denied_proxy[0].startswith(b"CONNECT mcp.example:443 ")
    assert b"secret" not in denied_proxy[0]


def test_failed_discovery_is_not_saved_as_an_empty_list(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _policy(monkeypatch, **PROXY)
    monkeypatch.setattr(TenantService, "get_by_id", classmethod(lambda *_a: SimpleNamespace(id="user-unit")))
    monkeypatch.setattr(MCPServerService, "get_by_name_and_tenant", classmethod(lambda *_a, **_kw: (False, None)))
    insert = Mock()
    monkeypatch.setattr(MCPServerService, "insert", insert)
    session = Mock()
    session.get_tools.side_effect = ExceptionGroup("secret", [MCPDestinationError(MCPFailure.MCP_PROXY_FAILED)])
    monkeypatch.setattr(api_utils, "MCPToolCallSession", Mock(return_value=session))
    close = Mock()
    monkeypatch.setattr(api_utils, "close_multiple_mcp_toolcall_sessions", close)
    response = client.post(
        "/api/v1/mcp/servers/import", json={"mcpServers": {"blocked": {"type": "sse", "url": "https://mcp.example/mcp"}, "other": {"type": "sse", "url": "https://not-allowed.example/"}}}
    )
    results = response.json()["data"]["results"]
    assert [r["error_code"] for r in results] == ["MCP_PROXY_FAILED", "MCP_POLICY_DENIED"]
    assert all(not r["success"] for r in results)
    assert "secret" not in response.text
    insert.assert_not_called()
    close.assert_called_once_with([session])


@pytest.mark.parametrize("server_type", ["sse", "streamable-http"])
async def test_sdk_reports_proxy_failure_through_preview_without_credentials(client: Any, denied_proxy: list[bytes], server_type: str) -> None:
    response = await asyncio.to_thread(
        client.post, "/api/v1/mcp/servers/preview/test", json={"server_type": server_type, "url": "https://mcp.example/secret", "headers": {"Authorization": "Bearer secret"}}
    )
    assert denied_proxy and all(b"secret" not in request for request in denied_proxy)
    assert response.json()["error_code"] == "MCP_PROXY_FAILED"
    assert "secret" not in response.text


@pytest.mark.parametrize(("status", "code"), [(401, "MCP_UNAUTHORIZED"), (403, "MCP_FORBIDDEN"), (410, "MCP_ENDPOINT_GONE"), (412, "MCP_PRECONDITION_FAILED"), (500, "MCP_CONNECTION_FAILED")])
def test_remote_failures_classified_without_echoing_the_http_exception(client: Any, monkeypatch: pytest.MonkeyPatch, status: int, code: str) -> None:
    _policy(monkeypatch, **PROXY)
    session = Mock()
    session.get_tools.side_effect = httpx2.HTTPStatusError("private remote details", request=httpx2.Request("GET", "https://mcp.example/secret"), response=httpx2.Response(status))
    route = sys.modules["api.apps.restful_apis.mcp"]
    monkeypatch.setattr(route, "MCPToolCallSession", Mock(return_value=session))
    monkeypatch.setattr(route, "close_multiple_mcp_toolcall_sessions", Mock())
    response = client.post("/api/v1/mcp/servers/preview/test", json={"server_type": "sse", "url": "https://mcp.example/secret"})
    assert response.status_code == 200 and response.json()["error_code"] == code
    assert "secret" not in response.text and "private remote details" not in response.text
