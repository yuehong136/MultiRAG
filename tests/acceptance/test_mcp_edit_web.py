"""Edit one MCP server through the browser and a local, negotiated tool list."""

import ipaddress
import json
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx2
import pytest
import sqlalchemy as sa
from playwright.sync_api import Page, Request, Response, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db.db_models import MCPServer
from common import safe_mcp_http
from common.mcp_outbound import McpOutboundConfig
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.product_acceptance import product_web_server
from tests.support.provider_instances import registered_provider
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api

VIEWPORT = (1440, 960)


@contextmanager
def _tool_server(monkeypatch: pytest.MonkeyPatch, release: threading.Event) -> Iterator[list[str]]:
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
                assert release.wait(9)
                reply = {"result": {"tools": [{"name": "search", "inputSchema": {"type": "object", "properties": {}}}]}}
            payload = json.dumps({"jsonrpc": "2.0", "id": message["id"], **reply}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with registered_provider(Supplier, "owned-mcp-editor") as origin:
        destination = urlsplit(origin)
        transport = httpx2.AsyncHTTPTransport.handle_async_request

        async def route(impl: httpx2.AsyncHTTPTransport, request: httpx2.Request) -> httpx2.Response:
            # Only the exact, policy-approved and pinned address reaches the fixture.
            assert request.url.host == "10.1.2.3" and request.headers["Host"] == "mcp-fixture.invalid"
            request.url = request.url.copy_with(host=destination.hostname, port=destination.port)
            return await transport(impl, request)

        monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", route)
        try:
            yield requests
        finally:
            release.set()


def _exercise(page: Page, view: WebAcceptance, engine: sa.Engine, row_id: str, release: threading.Event, errors: list[str], probes: list[str]) -> None:
    path = f"/api/v1/mcp/servers/{row_id}"
    writes: list[Request] = []

    def record(req: Request) -> None:
        if req.method == "PUT" and urlsplit(req.url).path == path:
            writes.append(req)

    def saved(res: Response) -> bool:
        return urlsplit(res.url).path == path and res.request.method == "PUT"

    def stored() -> str:
        with Session(engine) as db:
            row = db.get(MCPServer, row_id)
            assert row is not None
            assert row.variables["authorization_token"] == "controlled"
            assert "search" in row.variables["tools"]
            return row.description

    page.on("request", record)
    view._navigate(page, "/settings/mcp")
    actions = page.get_by_role("button", name="Actions for Tickets", exact=True)
    form = page.get_by_role("dialog").locator("form")
    close = page.get_by_role("dialog").get_by_role("button", name="Close", exact=True)
    description = form.get_by_label("Description")
    name = form.get_by_label("Server name")
    url = form.get_by_label("Server URL")

    def edit() -> None:
        actions.press("ArrowDown")
        page.get_by_role("menuitem", name="Edit config").click()
        expect(name).to_have_value("Tickets")
        assert "controlled" not in page.get_by_role("dialog").inner_text()

    for dismissal in ("Cancel", "Close", "Escape"):
        edit()
        description.fill("Discard me")
        if dismissal == "Escape":
            page.keyboard.press("Escape")
        elif dismissal == "Close":
            close.click()
        else:
            form.get_by_role("button", name="Cancel").click()
        expect(form).not_to_be_attached()
        expect(actions).to_be_focused()
        assert not writes and not probes and stored() == "Support"

    edit()
    description.fill("For our support team")
    name.fill("Existing")
    with page.expect_response(saved) as failed:
        form.get_by_role("button", name="Save changes").click()
    assert failed.value.json()["error_code"] == "MCP_DUPLICATE_NAME"
    assert errors == [f"Business error [102]: {path}"]
    errors.clear()
    expect(description).to_have_value("For our support team")
    assert len(writes) == 1 and stored() == "Support" and not probes
    view._screenshot(page, "retry", "light", VIEWPORT, status="Conflict keeps the entire draft available")

    name.fill("Tickets")
    url.fill("http://mcp-fixture.invalid/updated")
    with page.expect_response(saved) as updated:
        try:
            url.press("Enter")
            expect(form).to_have_attribute("aria-busy", "true")
            expect(close).to_be_disabled()
            page.keyboard.press("Escape")
            form.evaluate("(target) => target.requestSubmit()")
            expect(form).to_be_visible()
            view._screenshot(page, "saving", "light", VIEWPORT, status="Saving keeps this dialog open")
        finally:
            release.set()
    assert updated.value.json()["retcode"] == 0, (len(writes), probes, stored(), updated.value.json().get("error_code"))
    expect(form).not_to_be_attached()
    expect(actions).to_be_focused()
    assert len(writes) == 2 and probes == ["/updated"]
    assert all("tools" not in item.post_data_json.get("variables", {}) for item in writes)
    assert stored() == "For our support team"
    edit()
    expect(description).to_have_value("For our support team")
    expect(url).to_have_value("http://mcp-fixture.invalid/updated")
    close.click()
    expect(form).not_to_be_attached()


def test_mcp_editor_pending_and_retry(runtime_upload_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = runtime_upload_api
    ids = [uuid4().hex for _ in range(2)]
    report = Evidence(Path(os.environ.get("MULTIRAG_D_EVIDENCE_DIR", Path(env["record_path"]).parent)) / "mcp-editor", mode="full")
    client = ProductAPI(env["base"], env["jwt"], uuid4().hex)
    report.secrets.append(client.token)
    report.save()
    errors: list[str] = []
    release = threading.Event()
    env["journal"].event("reserve-mcp-editor", rows=ids)
    try:
        with Session(env["engine"]) as db:
            for row_id, name in zip(ids, ["Tickets", "Existing"], strict=True):
                db.add(
                    MCPServer(
                        id=row_id,
                        tenant_id=env["owners"][0],
                        name=name,
                        description="Support",
                        url="http://mcp-fixture.invalid/original",
                        server_type="streamable-http",
                        headers={"Authorization": "Bearer ${authorization_token}"},
                        variables={"tools": {"search": {"name": "search"}}, "authorization_token": "controlled"},
                    )
                )
            db.commit()
        with _tool_server(monkeypatch, release) as probes, product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            with view._context(browser, "light", VIEWPORT, errors) as context:
                context.add_init_script("localStorage.setItem('i18n_language','en-US')")
                page = context.new_page()
                view._observe(page, errors, [])
                try:
                    _exercise(page, view, env["engine"], ids[0], release, errors, probes)
                except BaseException:
                    view._screenshot(page, "failure", "light", VIEWPORT, status="Last state before failure")
                    raise
        assert not errors, errors
        report.completed = True
    finally:
        with Session(env["engine"]) as db:
            db.execute(sa.delete(MCPServer).where(MCPServer.id.in_(ids)))
            db.commit()
        with Session(env["engine"]) as db:
            assert not db.scalars(sa.select(MCPServer.id).where(MCPServer.id.in_(ids))).all()
        client.session.close()
        report.contact_sheets()
        report.save()
