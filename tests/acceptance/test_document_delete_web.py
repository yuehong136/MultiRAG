"""A failed document DELETE must keep its selection and only retry on the user's action."""

import os
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import sqlalchemy as sa
from playwright.sync_api import Page, Request, Route, expect, sync_playwright

from api.db.db_models import Document
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.product_acceptance import product_web_server
from tests.support.rest_document_contract import rest_documents as rest_documents
from tests.support.rest_document_contract import snapshot


def _confirm(page: Page, label: str) -> None:
    confirm = page.get_by_role("alertdialog").get_by_role("button", name=label, exact=True)
    expect(confirm).to_be_enabled()
    confirm.focus()
    confirm.press("Enter")


def _exercise(page: Page, view: WebAcceptance, env: dict[str, Any], doc_id: str, name: str, theme: Literal["light", "dark"], viewport: tuple[int, int]) -> None:
    path = "/api/v1" + view.api.path + "/documents"
    calls: list[str] = []
    wide = theme == "light"
    label = "Delete" if wide else "删除"
    selector = ("Select " if wide else "选择 ") + name

    def observe(request: Request) -> None:
        if request.method == "DELETE" or urlsplit(request.url).path.endswith("/document/rm"):
            calls.append(urlsplit(request.url).path)
            assert request.method == "DELETE" and request.post_data_json == {"ids": [doc_id]}

    def unavailable(route: Route) -> None:
        if route.request.method == "DELETE":
            route.fulfill(status=404, json={"detail": "Not Found"})
        else:
            route.fallback()

    page.on("request", observe)
    view._navigate(page, f"/knowledge/{view.api.dataset}/documents")
    selected = page.get_by_role("checkbox", name=selector, exact=True)
    selected.focus()
    selected.press("Space")
    expect(selected).to_be_checked()
    if wide:
        page.get_by_role("button", name=label, exact=True).click()
    else:
        page.get_by_role("button", name="操作", exact=True).click()
        page.get_by_role("menuitem", name=label, exact=True).click()
    dialog = page.get_by_role("alertdialog")
    expect(dialog).to_be_visible()
    if wide:
        expect(dialog.get_by_text("Delete 1 selected document?", exact=True)).to_be_visible()
    before = snapshot(env)
    page.route("**" + path, unavailable)
    _confirm(page, label)
    expect(page.get_by_text("Delete failed. Try again." if wide else "删除失败，请重试", exact=True).first).to_be_visible()
    expect(dialog).to_be_visible()
    assert calls == [path] and snapshot(env) == before
    view._screenshot(page, "rejected", theme, viewport, status="404 kept the confirmation")
    page.unroute("**" + path, unavailable)
    with page.expect_response(lambda res: res.request.method == "DELETE" and urlsplit(res.url).path == path) as sent:
        _confirm(page, label)
    assert sent.value.status == 200 and sent.value.json() == {"code": 0, "data": {"deleted": 1}}
    expect(dialog).not_to_be_visible()
    expect(page.get_by_text("Deleted 1 document." if wide else "成功删除 1 个文档", exact=True).first).to_be_visible()
    if wide:
        expect(page.get_by_role("link", name="Documents 1 document", exact=True)).to_be_visible()
    expect(page.get_by_text(name, exact=True)).to_have_count(0)
    expect(page.get_by_text("keep.txt", exact=True).first).to_be_visible()
    assert calls == [path, path]
    with env["engine"].connect() as conn:
        assert not conn.scalar(sa.select(Document.id).where(Document.id == doc_id))
    assert len(snapshot(env)["objects"]) == len(before["objects"]) - 1
    view._screenshot(page, "deleted", theme, viewport, status="Explicit retry confirmed")


def test_document_delete_retry(rest_documents: dict[str, Any], tmp_path: Path) -> None:
    env = rest_documents
    client = ProductAPI(env["base"], env["jwt"][0], env["datasets"][0])
    report = Evidence(Path(os.environ.get("MULTIRAG_D_EVIDENCE_DIR", tmp_path)) / "delete-ui", mode="full")
    report.secrets.append(client.token)
    report.metadata.update(embedding="No inference.", limits=["One controlled HTTP 404 per viewport. Real DELETE after manual retry."])
    try:
        keep = client.upload("keep.txt")
        with product_web_server(client.base, report) as web, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, web, lambda: None)
            for theme, viewport, language in [("light", (1400, 960), "en-US"), ("dark", (412, 915), "zh-CN")]:
                target = f"remove-{theme}.txt"
                doc_id = client.upload(target)
                errors: list[str] = []
                with view._context(browser, theme, viewport, errors) as context:
                    context.add_init_script(f"localStorage.setItem('i18n_language', '{language}')")
                    context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                    page = context.new_page()
                    view._observe(page, errors, [])
                    try:
                        _exercise(page, view, env, doc_id, target, theme, viewport)
                    except Exception:
                        view._screenshot(page, "failure", theme, viewport, status="Failed")
                        raise
                assert client.document(keep)["name"] == "keep.txt"
        report.completed = True
    finally:
        client.session.close()
        report.contact_sheets()
        report.save()
