"""Exercise a stale Langfuse confirmation without talking to a tracing provider."""

import os
from pathlib import Path
from typing import Any
from uuid import uuid4

from playwright.sync_api import Route, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db.db_models import TenantLangfuse
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.product_acceptance import product_web_server
from tests.support.rest_document_contract import call
from tests.support.rest_document_contract import rest_documents as rest_documents


def test_langfuse_stale_confirmation(rest_documents: dict[str, Any], tmp_path: Path) -> None:
    env = rest_documents
    owner, other = env["owners"]
    client = ProductAPI(env["base"], env["jwt"][0], env["datasets"][0])
    report = Evidence(Path(os.environ.get("MULTIRAG_D_EVIDENCE_DIR", tmp_path)) / "langfuse-confirm", mode="full")
    public, secret = uuid4().hex, uuid4().hex
    report.secrets.extend([client.token, public, secret])
    endpoint = "/api/v1/langfuse/api-key"
    try:
        with product_web_server(client.base, report) as web, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, web, lambda: None)
            for theme, viewport, language in [("light", (1440, 960), "en-US"), ("dark", (390, 844), "zh-CN")]:
                wide = theme == "light"
                with Session(env["engine"]) as writer:
                    # The malformed hostname is rejected before any outbound request.
                    for tenant in [owner, other] if wide else [owner]:
                        writer.add(TenantLangfuse(tenant_id=tenant, host="invalid host", public_key=public, secret_key=secret))
                    writer.commit()
                errors: list[str] = []
                replies: list[tuple[str, int, Any]] = []
                with view._context(browser, theme, viewport, errors) as context:
                    context.add_init_script(f"localStorage.setItem('i18n_language', '{language}')")
                    context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                    page = context.new_page()
                    view._observe(page, errors, [])

                    def relay(route: Route) -> None:
                        # A GET returns 102 for both missing and invalid configurations.
                        # Assert that protocol below instead of the generic success check.
                        reply = route.fetch(url=client.base + endpoint, max_redirects=0)
                        assert reply.status == 200 and public not in reply.text() and secret not in reply.text()
                        body = reply.json()
                        replies.append((route.request.method, body["code" if route.request.method == "GET" else "retcode"], body["data"]))
                        route.fulfill(response=reply)

                    page.route("**" + endpoint, relay)
                    try:
                        view._navigate(page, "/settings/api/keys")
                        assert not replies
                        page.get_by_role("button", name="Check connection" if wide else "检查连接", exact=True).press("Enter")
                        disconnect = "Disconnect" if wide else "断开连接"
                        page.get_by_role("button", name=disconnect, exact=True).press("Enter")
                        dialog = page.get_by_role("alertdialog")
                        expect(dialog).to_be_visible()
                        assert replies == [("GET", 102, {"configured": True})]
                        assert call(env, "DELETE", "/langfuse/api-key").json()["data"] is True
                        confirm = dialog.get_by_role("button", name=disconnect, exact=True)
                        if wide:
                            page.route("**" + endpoint, lambda route: route.fulfill(status=503, json={"retcode": 503}), times=1)
                            confirm.press("Enter")
                            expect(dialog.get_by_role("alert")).to_contain_text("Could not disconnect")
                        confirm.press("Enter")
                        expect(dialog).to_be_hidden()
                        status = page.get_by_text("Langfuse was already disconnected from this workspace." if wide else "此工作区已无 Langfuse 连接，无需再次断开。", exact=True)
                        expect(status).to_be_visible()
                        expect(page.get_by_role("button", name=disconnect, exact=True)).to_have_count(0)
                        assert replies[1:] == [("DELETE", 0, False), ("GET", 102, {"configured": False})]
                        assert replies[1][2] is False
                        with Session(env["engine"]) as reader:
                            assert reader.get(TenantLangfuse, owner) is None
                            assert reader.get_one(TenantLangfuse, other).secret_key == secret
                        status.scroll_into_view_if_needed()
                        view._screenshot(page, "absent", theme, viewport, status="Stale confirmation and fresh project state")
                    except Exception:
                        view._screenshot(page, "failure", theme, viewport, status="Failed")
                        raise
        report.completed = True
    finally:
        client.session.close()
        report.contact_sheets()
        report.save()
