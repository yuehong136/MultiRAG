"""Authenticated browser checks for compiled skill navigation and deletion."""

from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import pytest
from playwright.sync_api import Page, Request, expect, sync_playwright
from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker

from api import apps
from api.db.db_models import CompilationTemplateGroup, Knowledgebase, Task
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.compiled_skills import compiled_skills as compiled_skills
from tests.support.compiled_skills import published_skills, skill_parts
from tests.support.dataset_search_http import search_api as search_api
from tests.support.product_acceptance import product_web_server
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api


def _progress(env: dict[str, Any], value: float) -> None:
    with env["engine"].begin() as db:
        assert db.execute(update(Task).where(Task.id == env["task"]).values(progress=value)).rowcount == 1


def _narrow(page: Page, view: WebAcceptance, env: dict[str, Any]) -> None:
    _progress(env, 0.5)
    view._navigate(page, f"/knowledge/{env['dataset']}/compilation")
    page.get_by_role("radio", name="技能", exact=True).click()
    remove = page.get_by_role("button", name="删除这个技能", exact=True)
    expect(remove).to_be_disabled()
    actions = page.get_by_role("button", name="更多操作", exact=True)
    actions.click()
    expect(page.get_by_role("menuitem", name="删除全部技能", exact=True)).to_be_disabled()
    page.keyboard.press("Escape")
    directory = page.get_by_role("button", name="技能目录", exact=True)
    directory.click()
    sheet = page.get_by_role("dialog")
    search = sheet.get_by_role("searchbox", name="查找技能", exact=True)
    search.fill("UNRELATED")
    expect(sheet.get_by_role("link", name="alternate", exact=True)).to_be_hidden()
    item = sheet.get_by_role("link", name="unrelated-name", exact=True)
    expect(item).to_be_visible()
    view._screenshot(page, "filtered", "dark", (390, 844), status="Matching path in the narrow skills directory")
    item.press("Enter")
    expect(sheet).to_be_hidden()
    expect(page.locator("article")).to_contain_text("unrelated-name preview")
    expect(page.locator("article").get_by_role("heading", name="Overview", exact=True)).to_be_visible(timeout=15000)
    expect(page.locator("article")).not_to_contain_text("num_documents:")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    view._screenshot(page, "preview", "dark", (390, 844), status="Running generation disables deletion while reading the selected leaf")
    directory.click()
    expect(item).to_have_attribute("aria-current", "page")
    sheet.get_by_role("link", name="root/北 #1", exact=True).click()
    _progress(env, 1)
    actions.click()
    page.get_by_role("menuitem", name="刷新", exact=True).click()
    expect(remove).to_be_enabled()
    remove.click()
    dialog = page.get_by_role("alertdialog")
    expect(dialog).to_contain_text("root/北 #1")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(page.locator("article h2").first).to_have_text("root/北 #1")
    page.get_by_role("radio", name="百科", exact=True).click()
    expect(page.locator("article h2").first).to_have_text("Overview")
    page.get_by_role("radio", name="技能", exact=True).click()
    expect(page.locator("article h2").first).to_have_text("root/北 #1")
    directory.click()
    expect(search).to_have_value("")
    page.keyboard.press("Escape")


def _delete(page: Page, view: WebAcceptance, env: dict[str, Any], errors: list[str]) -> None:
    kb_id = env["dataset"]
    view._navigate(page, f"/knowledge/{kb_id}/compilation")
    page.get_by_role("radio", name="Skills", exact=True).click()
    leaf = page.get_by_role("link", name="unrelated-name", exact=True)
    leaf.click()
    expect(page.locator("article")).to_contain_text("unrelated-name preview")
    expect(page.locator("article").get_by_role("heading", name="Overview", exact=True)).to_be_visible(timeout=15000)
    expect(page.locator("article")).not_to_contain_text("num_documents:")
    with page.expect_download() as download:
        page.get_by_role("button", name="Download Markdown").click()
    assert download.value.suggested_filename == "unrelated-name.md"
    assert download.value.path().read_text(encoding="utf-8-sig").startswith("---\nname: unrelated-name\n")
    toggle = page.get_by_role("button", name="Show or hide the skills under root/北 #1", exact=True)
    toggle.press("Enter")
    expect(leaf).to_be_hidden()
    toggle.press("Enter")
    expect(leaf).to_have_attribute("aria-current", "page")
    view._screenshot(page, "reading", "light", (1400, 960), status="Keyboard directory navigation and the selected Markdown skill")
    branch = page.get_by_role("link", name="root/北 #1", exact=True)
    branch.click()
    page.reload(wait_until="networkidle")
    expect(branch).to_have_attribute("aria-current", "page")
    page.get_by_role("button", name="Delete this skill", exact=True).click()
    dialog = page.get_by_role("alertdialog")
    confirm = dialog.get_by_role("button", name="Delete", exact=True)
    expect(dialog).to_contain_text("all skills under it")
    expect(dialog).to_contain_text("root/北 #1")
    # A compiler wins the dataset lock after confirmation was opened.
    _progress(env, 0.25)
    with page.expect_response(lambda r: r.request.method == "DELETE") as blocked:
        confirm.click()
    assert blocked.value.status == 409
    assert errors == ["HTTP 409: " + urlsplit(blocked.value.url).path], errors
    errors.pop()
    expect(dialog.get_by_role("alert")).to_be_visible()
    assert len(published_skills(env)) == 6
    view._screenshot(page, "conflict", "light", (1400, 960), status="Concurrent compile rejected, retry available")
    _progress(env, 1)
    read_details: list[str] = []

    def observe(request: Request) -> None:
        path = unquote(urlsplit(request.url).path)
        # The rejected delete refreshed the live reader when compilation ended.
        # From the retry onward, the client must only request the next page.
        if request.method == "DELETE":
            read_details.clear()
        elif request.method == "GET" and f"/datasets/{kb_id}/skills/" in path:
            read_details.append(path)

    page.on("request", observe)
    with page.expect_response(lambda r: r.request.method == "DELETE") as deleted:
        confirm.click()
    assert deleted.value.status == 200 and deleted.value.json()["data"] == {"deleted": 2}
    expect(dialog).to_be_hidden()
    selected = page.get_by_role("navigation", name="Skills", exact=True).get_by_role("link", name="root", exact=True)
    expect(selected).to_be_focused()
    expect(selected).to_have_attribute("aria-current", "page")
    expect(leaf).to_have_count(0)
    expect(page.locator("article h2").first).to_have_text("root")
    sibling = page.get_by_role("link", name="root/北 #1-more", exact=True)
    expect(sibling).to_be_visible()
    assert read_details == [f"/api/v1/datasets/{kb_id}/skills/root"]
    current = published_skills(env)
    assert len(current) == 4 and skill_parts(env) == {part for row in current for part in row["parts"]}
    # Imported trees may outlive their job ID.
    with env["engine"].begin() as db:
        db.execute(update(Knowledgebase).where(Knowledgebase.id == kb_id).values(skill_task_id=None))
    page.reload(wait_until="networkidle")
    page.get_by_role("radio", name="Skills", exact=True).click()
    expect(page.get_by_role("button", name="Delete results", exact=True)).to_have_count(0)
    more = page.get_by_role("button", name="More actions", exact=True)
    more.click()
    page.get_by_role("menuitem", name="Delete all skills", exact=True).click()
    confirm = dialog.get_by_role("button", name="Confirm", exact=True)
    with page.expect_response(lambda r: r.request.method == "DELETE") as cleared:
        confirm.click()
    assert cleared.value.status == 200 and cleared.value.json()["data"] == {"deleted": 4}
    expect(dialog).to_be_hidden()
    expect(more).to_be_focused()
    expect(page.get_by_text("Turn your documents into skills", exact=True)).to_be_visible()
    assert not read_details
    page.remove_listener("request", observe)
    assert not published_skills(env) and not published_skills(env, "skill_retired") and not skill_parts(env)
    with Session(env["engine"]) as db:
        dataset = db.get(Knowledgebase, kb_id)
        assert dataset and dataset.skill_task_id is None and dataset.skill_task_finish_at is None


def _template_group(page: Page, view: WebAcceptance, env: dict[str, Any]) -> None:
    # This editor shares a route with the two published result panes.
    page.get_by_role("radio", name="Documents & rules", exact=True).click()
    page.get_by_role("button", name="New template group", exact=True).click()
    form = page.locator('form:has(ol[aria-label="Template setup"])')
    submit = form.locator('button[type="submit"]')
    name = "Maps " + env["dataset"][:8]
    form.get_by_label("Group name", exact=True).fill(name)
    submit.click()
    form.get_by_role("checkbox", name="Knowledge graph", exact=True).click()
    panel = form.locator("details").filter(has=page.get_by_text("Entity fields", exact=False))
    summary = panel.locator("summary")
    summary.click()
    panel.get_by_role("button", name="Add field").click()
    custom = panel.locator("fieldset").last
    field = custom.get_by_role("textbox", name="Type", exact=True)
    field.fill(" person ")
    custom.get_by_role("textbox", name="Description", exact=True).fill("Roadside settlement")
    summary.click()
    submit.click()
    expect(field).to_be_focused()
    field.fill("Village")
    assert field.evaluate("(node) => getComputedStyle(node).resize") == "vertical"
    field.scroll_into_view_if_needed()
    view._screenshot(page, "custom-field", "light", (1400, 960), status="Reopened invalid field corrected to a custom type")
    endpoint = "/compilation-template-groups"
    with page.expect_response(lambda r: r.request.method == "POST" and urlsplit(r.url).path.endswith(endpoint)) as created:
        submit.click()
    assert created.value.status == 200 and created.value.json()["code"] == 0
    saved = created.value.json()["data"]
    group_id = saved["id"]
    env["journal"].event("owned-template-group", group=group_id)
    try:
        child_id = saved["templates"][0]["id"]
        assert child_id != "knowledge_graph"
        edit = page.get_by_text(name, exact=True).locator("..").get_by_role("button", name="Edit", exact=True)
        for change in ("Discarded", "Maps updated"):
            page.get_by_text("Manage knowledge compilation templates", exact=True).click()
            edit.click()
            group_name = form.get_by_label("Group name", exact=True)
            expect(group_name).to_have_value(name)
            group_name.fill(change)
            submit.click()
            summary.click()
            expect(field).to_have_value("Village")
            if change == "Discarded":
                form.get_by_role("button", name="Cancel", exact=True).click()
                continue
            with page.expect_response(lambda r: r.request.method == "PUT" and urlsplit(r.url).path.endswith(endpoint + "/" + group_id)) as changed:
                submit.click()
            assert changed.value.status == 200 and changed.value.json()["code"] == 0
        expect(page.get_by_role("button", name="New template group", exact=True)).to_be_visible()
        with Session(env["engine"]) as db:
            row = db.get(CompilationTemplateGroup, group_id)
            assert row and row.name == "Maps updated" and row.scope == "file"
            assert row.templates[0]["id"] == child_id
            assert row.templates[0]["config"]["entity"]["fields"][-1]["type"] == "Village"
    finally:
        view.api.request("DELETE", endpoint + "/" + group_id)
        with Session(env["engine"]) as db:
            assert db.get(CompilationTemplateGroup, group_id) is None
        env["journal"].event("template-group-sql-absent", group=group_id)


def test_compilation_group_from_published_skills(compiled_skills: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Editing template groups must leave the published skill and its search entries intact."""
    env = compiled_skills
    monkeypatch.setattr(apps, "SessionLocal", sessionmaker(env["engine"], expire_on_commit=False))
    client = ProductAPI(env["base"], env["jwt"], env["dataset"])
    report = Evidence(Path(env["record_path"]).parent / "skill-template-group", mode="full")
    report.metadata.update(dataset=env["dataset"], limits=["Published fixture. No inference or compilation worker."])
    report.secrets.append(env["jwt"])
    report.save()
    initial = skill_parts(env)
    paths: list[str] = []
    try:
        with product_web_server(env["base"], report) as web, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, web, lambda: None)
            errors: list[str] = []
            with view._context(browser, "light", (1400, 960), errors) as context:
                context.add_init_script("localStorage.setItem('i18n_language', 'en-US');")
                context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                page = context.new_page()
                view._observe(page, errors, [])
                page.on("request", lambda req: paths.append(urlsplit(req.url).path))
                try:
                    view._navigate(page, f"/knowledge/{env['dataset']}/compilation")
                    page.get_by_role("radio", name="Skills", exact=True).click()
                    leaf = page.get_by_role("link", name="unrelated-name", exact=True)
                    leaf.press("Enter")
                    expect(leaf).to_have_attribute("aria-current", "page")
                    expect(page.locator("article")).to_contain_text("unrelated-name preview")
                    _template_group(page, view, env)
                    page.get_by_role("radio", name="Skills", exact=True).click()
                    expect(leaf).to_be_visible()
                    assert not errors, errors
                    assert "/api/v1/compilation-template-groups" in paths
                    assert not any("compilation_template" in path for path in paths)
                except Exception:
                    view._screenshot(page, "failure", "light", (1400, 960), status="Template editor failed")
                    raise
        assert initial and skill_parts(env) == initial
        assert len(published_skills(env)) == 6
        report.completed = True
    finally:
        client.session.close()
        report.contact_sheets()
        report.save()


def test_browse_and_delete_compiled_skills(compiled_skills: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = compiled_skills
    monkeypatch.setattr(apps, "SessionLocal", sessionmaker(env["engine"], expire_on_commit=False))
    client = ProductAPI(env["base"], env["jwt"], env["dataset"])
    report = Evidence(Path(env["record_path"]).parent / "compiled-skills", mode="full")
    report.metadata.update(dataset=env["dataset"], limits=["Published fixture. No inference or compilation worker."])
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
                    page.on("request", lambda req: deletes.append(unquote(urlsplit(req.url).path)) if req.method == "DELETE" else None)
                    if theme == "dark":
                        _narrow(page, view, env)
                        assert not deletes
                    else:
                        _delete(page, view, env, errors)
                        _template_group(page, view, env)
        endpoint = f"/api/v1/datasets/{env['dataset']}/skills"
        assert deletes == [endpoint + "/root/北 #1", endpoint + "/root/北 #1", endpoint]
        report.metadata.update(delete_paths=deletes)
        report.contact_sheets()
        report.completed = True
        report.save()
    finally:
        client.session.close()
