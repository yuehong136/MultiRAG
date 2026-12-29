"""Import independent MCP entries and read committed rows through a fresh session."""

import ipaddress
import json
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx2
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.apps.restful_apis import mcp_api
from api.db.db_models import MCPServer
from api.utils.api_utils import async_current_user
from common import safe_mcp_http
from common.mcp_outbound import McpOutboundConfig
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.provider_instances import registered_provider

pytestmark = pytest.mark.integration


def test_multi_import_preserves_tool_settings_and_retry_identity(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _ = http
    client.app.include_router(mcp_api.router, prefix="/api/v1")
    policy = McpOutboundConfig.model_validate({"allowed_addresses": ["mcp-fixture.invalid:80"]})
    monkeypatch.setattr(safe_mcp_http, "get_app_config", lambda: SimpleNamespace(mcp_outbound=policy))
    monkeypatch.setattr(safe_mcp_http, "resolve_url_addresses", lambda host: [ipaddress.ip_address("10.1.2.3")])
    requests: list[str] = []

    class Supplier(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.headers["Authorization"] == "Bearer controlled"
            method = message["method"]
            if method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            reply: dict[str, Any]
            if method == "server/discover":
                # Exercise the SDK's real negotiation with a 2025-11-25 server.
                reply = {"error": {"code": -32601, "message": "Method not found"}}
            elif method == "initialize":
                reply = {"result": {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}, "serverInfo": {"name": "test", "version": "1.0"}}}
            else:
                assert method == "tools/list"
                requests.append(self.path)
                reply = {"result": {"tools": [{"name": "search", "inputSchema": {"type": "object", "properties": {}}}]}}
            payload = json.dumps({"jsonrpc": "2.0", "id": message["id"], **reply}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    path = "/api/v1/mcp/servers"
    good = {"type": "streamable-http", "url": "http://mcp-fixture.invalid/mcp", "authorization_token": "controlled", "variables": {"tenant_label": "owned", "tools": {"forged": {}}}}
    merged = {"mcpServers": {"z": good, "a": {**good, "url": "http://127.0.0.1:1/blocked"}, "b": good}}
    with registered_provider(Supplier, "owned-mcp-import") as origin:
        destination = urlsplit(origin)
        transport = httpx2.AsyncHTTPTransport.handle_async_request

        async def route(impl: httpx2.AsyncHTTPTransport, request: httpx2.Request) -> httpx2.Response:
            # Only the exact, policy-approved and pinned address reaches the fixture.
            assert request.url.host == "10.1.2.3" and request.headers["Host"] == "mcp-fixture.invalid"
            request.url = request.url.copy_with(host=destination.hostname, port=destination.port)
            return await transport(impl, request)

        monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", route)
        override = client.app.dependency_overrides.pop(async_current_user)
        try:
            assert client.post(path + "/import", json=merged).status_code == 401 and not requests
        finally:
            client.app.dependency_overrides[async_current_user] = override

        def rows() -> dict[str, str]:
            with Session(engine) as reader:
                servers = reader.scalars(select(MCPServer)).all()
                for server in servers:
                    assert server.tenant_id == owner and server.variables["authorization_token"] == "controlled"
                    assert server.variables["tenant_label"] == "owned" and set(server.variables["tools"]) == {"search"}
                return {server.name: server.id for server in servers}

        assert rows() == {}
        response = client.post(path + "/import", json=merged)
        assert response.status_code == 200 and "controlled" not in response.text
        results = response.json()["data"]["results"]
        assert [(r["server"], r["success"]) for r in results] == [("z", True), ("a", False), ("b", True)]
        assert results[1]["error_code"] == "MCP_NON_PUBLIC" and requests == ["/mcp", "/mcp"]
        inserted = rows()
        assert set(inserted) == {"z", "b"}
        retry = client.post(path + "/import", json={"mcpServers": {"a": good}}).json()["data"]["results"]
        assert retry[0]["success"] and retry[0]["server"] == "a"
        dup = client.post(path + "/import", json={"mcpServers": {"z": good}}).json()["data"]["results"]
        assert dup[0]["success"] and dup[0]["server"] == "z" and dup[0]["new_name"] == "z_0"
        saved = rows()
        assert set(saved) == {"z", "b", "a", "z_0"} and inserted.items() <= saved.items()
        assert requests == ["/mcp"] * 4
        client.app.dependency_overrides[async_current_user] = lambda: SimpleNamespace(id=uuid4().hex)
        try:
            assert client.delete(path + "/" + saved["a"]).json()["retcode"] != 0
        finally:
            client.app.dependency_overrides[async_current_user] = override
        assert rows() == saved


def test_mcp_list_pages_are_tenant_scoped_and_stably_ordered(http: tuple[Any, ...]) -> None:
    client, owner, engine, _ = http
    client.app.include_router(mcp_api.router, prefix="/api/v1")
    path = "/api/v1/mcp/servers"
    ids = [uuid4().hex for _ in range(33)]
    with Session(engine) as db:
        for i, identifier in enumerate(ids):
            db.add(
                MCPServer(
                    id=identifier,
                    tenant_id=owner if i < 32 else uuid4().hex,
                    name=f"entry-{i:02d}",
                    create_time=1700000000000 + i,
                    server_type="sse",
                    url="https://example.invalid/mcp",
                    headers={"private": "omitted"},
                )
            )
        db.commit()

    def inventory() -> list[tuple[str, str]]:
        with Session(engine) as reader:
            return [(row.id, row.name) for row in reader.scalars(select(MCPServer).where(MCPServer.id.in_(ids)).order_by(MCPServer.name))]

    before = inventory()
    assert len(before) == 33
    for page, expected in [(1, ids[:30]), (2, ids[30:32]), (3, [])]:
        response = client.get(path, params={"page": page, "orderby": "name", "desc": "false"})
        assert response.status_code == 200 and response.json()["retcode"] == 0
        data = response.json()["data"]
        assert data["total"] == 32
        assert [row["id"] for row in data["mcp_servers"]] == expected
        assert all("headers" not in row for row in data["mcp_servers"])
    data = client.get(path, params={"mcp_ids": [ids[0], ids[-1]], "keywords": "entry"}).json()["data"]
    assert data["total"] == 1 and data["mcp_servers"][0]["id"] == ids[0]
    for query in ("page_size=0", "page_size=101", "page=1&page=2", "orderby=headers"):
        assert client.get(path + "?" + query).status_code == 422
    auth = client.app.dependency_overrides.pop(async_current_user)
    try:
        assert client.get(path).status_code == 401
    finally:
        client.app.dependency_overrides[async_current_user] = auth
    assert inventory() == before
