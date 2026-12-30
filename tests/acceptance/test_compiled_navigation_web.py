"""Read and edit a published document outline through the actual browser and SQL API."""

from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from playwright.sync_api import Page, expect, sync_playwright
from sqlalchemy import delete
from sqlalchemy.orm import Session, sessionmaker

from api import apps
from api.db.db_models import CompilationTemplateGroup, Task
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.compiled_navigation import compiled_navigation as compiled_navigation
from tests.support.compiled_navigation import navigation_parts, published_navigation
from tests.support.dataset_search_http import search_api as search_api
from tests.support.product_acceptance import product_web_server
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api

Data = dict[str, Any]


def _browse(page: Page, view: WebAcceptance, env: Data) -> None:
    view._navigate(page, f"/knowledge/{env['dataset']}/compilation")
    page.get_by_role("radio", name="目录树与页面索引", exact=True).click()
    page.get_by_role("button", name="Orchard and ocean", exact=True).press("Enter")
    page.get_by_role("button", name="Orchard", exact=True).click()
    expect(page.get_by_text("Apple season", exact=True)).to_be_visible()
    links = page.get_by_role("link", name="doc.txt")
    expect(links).to_have_count(2)
    assert {link.get_attribute("href") for link in links.all()} == {f"/knowledge/{env['dataset']}/documents/{doc}/chunks" for doc in env["docs"][:2]}
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    view._screenshot(page, "outline", "dark", (390, 844), status="Expanded hierarchy and duplicate file names with distinct source links")
    requests: list[str] = []
    page.on("request", lambda req: requests.append(req.url) if "/navigation" in urlsplit(req.url).path else None)
    search = page.get_by_role("searchbox", name="搜索文档、摘要或章节", exact=True)
    search.fill("  PEAR  ")
    search.press("Enter")
    expect(page.locator("mark").filter(has_text="Pear")).to_be_visible()
    expect(links).to_have_count(1)
    assert links.get_attribute("href") == f"/knowledge/{env['dataset']}/documents/{env['docs'][1]}/chunks"
    expect(page.get_by_role("button", name="Orchard", exact=True)).to_have_attribute("aria-expanded", "true")
    assert [parse_qs(urlsplit(url).query) for url in requests] == [{"keywords": ["PEAR"]}]
    view._screenshot(page, "outline-search", "dark", (390, 844), status="One matching document, both ancestors and the matching phrase")
    search.fill("unmatched-query")
    search.press("Enter")
    expect(page.get_by_text("未找到匹配内容，请更换关键词。", exact=True)).to_be_visible()
    search.press("Escape")
    expect(page.get_by_role("button", name="Orchard and ocean", exact=True)).to_have_attribute("aria-expanded", "false")
    page.get_by_role("button", name="清空目录树", exact=True).click()
    expect(page.get_by_role("alertdialog")).to_contain_text("源文档")
    page.keyboard.press("Escape")
    expect(page.get_by_role("alertdialog")).to_be_hidden()
    assert len(published_navigation(env)) == 6
    page.reload(wait_until="networkidle")
    expect(page.get_by_role("button", name="Orchard and ocean", exact=True)).to_be_visible()
    assert parse_qs(urlsplit(page.url).query)["view"] == ["navigation"]


def _remove(page: Page, view: WebAcceptance, env: Data, errors: list[str]) -> None:
    view._navigate(page, f"/knowledge/{env['dataset']}/compilation")
    page.get_by_role("radio", name="Outline & page index", exact=True).click()
    page.get_by_role("button", name="Orchard and ocean", exact=True).click()
    remove = page.get_by_role("button", name="Remove Orchard from outline", exact=True)
    remove.click()
    dialog = page.get_by_role("alertdialog")
    expect(dialog).to_contain_text("2 document links")
    confirm = dialog.get_by_role("button", name="Delete", exact=True)
    task = uuid4().hex
    try:
        with Session(env["engine"]) as db:
            db.add(Task(id=task, doc_id=env["doc"], task_type="parse", progress=0.25))
            db.commit()
        with page.expect_response(lambda r: r.request.method == "DELETE") as blocked:
            confirm.click()
        assert blocked.value.status == 409
        assert errors == ["HTTP 409: " + urlsplit(blocked.value.url).path], errors
        errors.clear()
        expect(dialog.get_by_role("alert")).to_be_visible()
        expect(confirm).to_be_disabled()
        view._screenshot(page, "conflict", "light", (1400, 960), status="Active compiler blocks deletion and requires renewed confirmation")
        page.keyboard.press("Escape")
    finally:
        with env["engine"].begin() as db:
            db.execute(delete(Task).where(Task.id == task))
    remove.click()
    with page.expect_response(lambda r: r.request.method == "DELETE") as branch:
        confirm.click()
    assert branch.value.status == 200 and branch.value.json()["data"] == {"deleted": 3}
    expect(dialog).to_be_hidden()
    expect(page.get_by_role("heading", name="Outline & page index (1)", exact=True)).to_be_visible()
    expect(remove).to_have_count(0)
    current = published_navigation(env)
    assert len(current) == 3 and navigation_parts(env) == {part for row in current for part in row["parts"]}
    page.get_by_role("button", name="Clear outline", exact=True).click()
    expect(dialog).to_contain_text("Source documents")
    view._screenshot(page, "confirm", "light", (1400, 960), status="Separate confirmation for clearing all remaining links")
    with page.expect_response(lambda r: r.request.method == "DELETE") as cleared:
        confirm.click()
    assert cleared.value.status == 200 and cleared.value.json()["data"] == {"deleted": 3}
    expect(page.get_by_text("No document outline yet.", exact=False)).to_be_visible()
    expect(page.get_by_role("button", name="Clear outline")).to_have_count(0)
    assert not published_navigation(env) and not published_navigation(env, "nav_retired") and not navigation_parts(env)


def _save_templates(page: Page, view: WebAcceptance, env: Data) -> None:
    page.get_by_role("radio", name="Documents & rules", exact=True).click()
    page.get_by_role("button", name="New template group", exact=True).click()
    form = page.locator('form:has(ol[aria-label="Template setup"])')
    submit = form.locator('button[type="submit"]')
    name = "Atlas " + env["dataset"][:8]
    form.get_by_label("Group name", exact=True).fill(name)
    submit.click()
    form.get_by_role("checkbox", name="Knowledge graph", exact=True).click()
    names = form.get_by_label("Template name", exact=True)
    expect(names).to_have_count(1)
    expect(names.first).to_have_value("Knowledge graph")
    tree = "Tree — RAPTOR-based document tree"
    names.first.fill(tree)
    add_tree = form.get_by_role("checkbox", name=tree, exact=True)
    add_tree.click()
    expect(names.nth(1)).to_have_value(tree + " 2")
    add_tree.click()
    expect(names).to_have_count(1)
    expect(names.first).to_have_value(tree)
    add_tree.click()
    expect(names.nth(1)).to_have_value(tree + " 2")
    names.nth(1).scroll_into_view_if_needed()
    view._screenshot(page, "template-name", "light", (1400, 960), status="Second template gets a distinct title without changing the first")
    endpoint = "/compilation-template-groups"
    with page.expect_response(lambda r: r.request.method == "POST" and urlsplit(r.url).path.endswith(endpoint)) as created:
        submit.click()
    assert created.value.status == 200 and created.value.json()["code"] == 0
    saved = created.value.json()["data"]
    group_id = saved["id"]
    env["journal"].event("owned-template-group", group=group_id)
    path = endpoint + "/" + group_id
    try:
        children = saved["templates"]
        identifiers = [t["id"] for t in children]
        assert len(set(identifiers)) == 2 and not {"knowledge_graph", "tree"}.intersection(identifiers)
        assert [t["name"] for t in children] == [tree, tree + " 2"]
        assert [t["kind"] for t in children] == ["knowledge_graph", "tree"]
        assert view.api.request("GET", path)["templates"] == children
        page.get_by_text("Manage knowledge compilation templates", exact=True).click()
        page.get_by_text(name, exact=True).locator("..").get_by_role("button", name="Edit", exact=True).click()
        submit.click()
        expect(names.first).to_have_value(tree)
        expect(names.nth(1)).to_have_value(tree + " 2")
        names.nth(1).fill("Coast summary")
        with page.expect_response(lambda r: r.request.method == "PUT" and urlsplit(r.url).path.endswith(path)) as changed:
            submit.click()
        assert changed.value.status == 200 and changed.value.json()["code"] == 0
        current = view.api.request("GET", path)["templates"]
        assert current == [children[0], {**children[1], "name": "Coast summary"}]
        with Session(env["engine"]) as db:
            row = db.get(CompilationTemplateGroup, group_id)
            assert row and row.name == name and row.scope == "file"
            assert [t["id"] for t in row.templates] == identifiers
            assert [t["name"] for t in row.templates] == [tree, "Coast summary"]
            assert row.templates[1]["config"]["raptor"] == children[1]["config"]["raptor"]
    finally:
        view.api.request("DELETE", path)
        with Session(env["engine"]) as db:
            assert db.get(CompilationTemplateGroup, group_id) is None
        env["journal"].event("template-group-sql-absent", group=group_id)


def test_read_and_clear_navigation(compiled_navigation: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    env = compiled_navigation
    monkeypatch.setattr(apps, "SessionLocal", sessionmaker(env["engine"], expire_on_commit=False))
    client = ProductAPI(env["base"], env["jwt"], env["dataset"])
    report = Evidence(Path(env["record_path"]).parent / "compiled-navigation", mode="full")
    report.metadata.update(dataset=env["dataset"], embedding="Controlled vectors, published SQL and Milvus rows", limits=["No model calls or generation worker"])
    report.secrets.append(env["jwt"])
    report.save()
    deletes: list[str] = []
    try:
        with product_web_server(env["base"], report) as web, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, web, lambda: None)
            for theme, size, locale in [("dark", (390, 844), "zh-CN"), ("light", (1400, 960), "en-US")]:
                errors: list[str] = []
                with view._context(browser, theme, size, errors) as context:
                    context.add_init_script(f"localStorage.setItem('i18n_language', '{locale}');")
                    context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                    page = context.new_page()
                    view._observe(page, errors, [])
                    page.on("request", lambda req: deletes.append(urlsplit(req.url).path) if req.method == "DELETE" else None)
                    if theme == "dark":
                        _browse(page, view, env)
                        assert not deletes
                    else:
                        _remove(page, view, env, errors)
                        _save_templates(page, view, env)
        base = f"/api/v1/datasets/{env['dataset']}/navigation"
        assert deletes == [base + "/" + env["tree"][1]["id"]] * 2 + [base]
        report.metadata.update(delete_paths=deletes)
        report.contact_sheets()
        report.completed = True
        report.save()
    finally:
        client.session.close()
