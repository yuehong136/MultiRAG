"""Only explicitly confirmed, idle documents may leave a mixed selection."""

import os
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import sqlalchemy as sa
from playwright.sync_api import Page, Request, expect, sync_playwright

from api.db.db_models import Document
from common.constants import TaskStatus
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.product_acceptance import product_web_server
from tests.support.rest_document_contract import rest_documents as rest_documents
from tests.support.rest_document_contract import snapshot


def _delete(page: Page, wide: bool) -> None:
    if wide:
        page.get_by_role("button", name="Delete", exact=True).click()
    else:
        page.get_by_role("button", name="操作", exact=True).click()
        page.get_by_role("menuitem", name="删除", exact=True).click()


def _exercise(page: Page, view: WebAcceptance, env: dict[str, Any], theme: Literal["light", "dark"], size: tuple[int, int]) -> None:
    wide = theme == "light"
    path = "/api/v1" + view.api.path + "/documents"
    target = f"notes-{theme}.txt"
    doc_id = view.api.upload(target)
    deletes: list[dict[str, Any]] = []

    def observe(request: Request) -> None:
        if request.method == "DELETE":
            assert urlsplit(request.url).path == path
            deletes.append(request.post_data_json)

    page.on("request", observe)
    view._navigate(page, f"/knowledge/{view.api.dataset}/documents")
    if wide:
        expect(page.locator('[data-slot="document-status-summary"]')).to_contain_text("Queued")
    prefix = "Select " if wide else "选择 "
    busy = [page.get_by_role("checkbox", name=prefix + name, exact=True) for name in ("processing.txt", "queued.txt")]
    for check in busy:
        check.focus()
        check.press("Space")
        expect(check).to_be_checked()
    before = snapshot(env)
    _delete(page, wide)
    warning = "All selected documents are queued or parsing. Try again when processing finishes." if wide else "所选文档均在排队或解析中，处理结束后可删除。"
    expect(page.get_by_text(warning, exact=True).first).to_be_visible()
    dialog = page.get_by_role("alertdialog")
    expect(dialog).not_to_be_visible()
    assert not deletes and snapshot(env) == before

    idle = page.get_by_role("checkbox", name=prefix + target, exact=True)
    idle.focus()
    idle.press("Space")
    _delete(page, wide)
    text = "Delete 1 document? 2 queued or parsing will stay selected." if wide else "将删除 1 个文档。已跳过 2 个排队或解析中的文档。"
    expect(dialog.get_by_text(text, exact=True)).to_be_visible()
    view._screenshot(page, "mixed", theme, size, status="Confirm only one eligible document")
    dialog.get_by_role("button", name="Cancel" if wide else "取消", exact=True).click()
    expect(dialog).not_to_be_visible()
    assert not deletes and snapshot(env) == before

    _delete(page, wide)
    with page.expect_response(lambda response: response.request.method == "DELETE" and urlsplit(response.url).path == path) as response:
        dialog.get_by_role("button", name="Delete" if wide else "删除", exact=True).press("Enter")
    assert response.value.json() == {"code": 0, "data": {"deleted": 1}}
    expect(dialog).not_to_be_visible()
    expect(idle).not_to_be_visible()
    for check in busy:
        expect(check).to_be_checked()
    assert deletes == [{"ids": [doc_id]}]
    with env["engine"].connect() as conn:
        assert not conn.scalar(sa.select(Document.id).where(Document.id == doc_id))
        saved = conn.execute(sa.select(Document.name, Document.run).where(Document.kb_id == view.api.dataset)).all()
        assert dict(saved) == {"processing.txt": TaskStatus.RUNNING.value, "queued.txt": TaskStatus.SCHEDULE.value}
    assert len(snapshot(env)["objects"]) == len(before["objects"]) - 1
    view._screenshot(page, "retained", theme, size, status="Queued and processing rows remain selected")


def test_bulk_delete_skips_processing_documents(rest_documents: dict[str, Any], tmp_path: Path) -> None:
    env = rest_documents
    client = ProductAPI(env["base"], env["jwt"][0], env["datasets"][0])
    report = Evidence(Path(os.environ.get("MULTIRAG_D_EVIDENCE_DIR", tmp_path)) / "bulk-delete-ui", mode="full")
    report.secrets.append(client.token)
    try:
        for name, status in [("processing.txt", TaskStatus.RUNNING), ("queued.txt", TaskStatus.SCHEDULE)]:
            doc_id = client.upload(name)
            with env["engine"].begin() as db:
                db.execute(sa.update(Document).where(Document.id == doc_id).values(run=status.value))
        with product_web_server(client.base, report) as web, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, web, lambda: None)
            for theme, size, locale in [("light", (1400, 960), "en-US"), ("dark", (412, 915), "zh-CN")]:
                errors: list[str] = []
                with view._context(browser, theme, size, errors) as context:
                    context.add_init_script(f"localStorage.setItem('i18n_language', '{locale}')")
                    context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                    page = context.new_page()
                    view._observe(page, errors, [])
                    try:
                        _exercise(page, view, env, theme, size)
                    except Exception:
                        view._screenshot(page, "failure", theme, size, status="Failed")
                        raise
        report.completed = True
    finally:
        client.session.close()
        report.contact_sheets()
        report.save()
