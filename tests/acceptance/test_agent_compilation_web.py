"""Mixed Agent directory and group editor against real HTTP, with independent SQL reads."""

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from playwright.sync_api import Page, expect, sync_playwright
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import CompilationTemplateGroup, Knowledgebase, UserCanvas
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.agent_tags import seed_agent, tags_http_api
from tests.support.database import scratch_database
from tests.support.product_acceptance import product_web_server

GROUP_PATH = "/api/v1/compilation_template_groups"
TYPE = "compilation_template_group"


def _read(env: dict[str, Any], group_id: str) -> list[dict[str, Any]]:
    with Session(env["engine"]) as db:
        group = db.get(CompilationTemplateGroup, group_id)
        assert group is not None and group.tenant_id == env["owners"][0]
        return group.templates


def _desktop(page: Page, view: WebAcceptance, env: dict[str, Any]) -> str:
    view._navigate(page, "/agents")
    page.get_by_role("button", name="New agent", exact=True).click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_text("Template group", exact=True).click()
    dialog.locator("#new-agent-name").fill("Field notes")
    dialog.get_by_role("button", name="Configure templates").click()
    expect(page.get_by_label("Group name", exact=True)).to_have_value("Field notes")
    assert urlsplit(page.url).path == "/agents/compilation"
    save = page.locator("form:has([aria-current=step]) button[type=submit]")
    save.click()
    page.get_by_role("checkbox", name="Knowledge graph", exact=True).click()
    page.get_by_role("checkbox", name="Tree — RAPTOR-based document tree").click()
    expect(page.get_by_role("checkbox", name="Wiki")).to_be_disabled()
    page.get_by_label("Template name", exact=True).first.fill("Project graph")
    order = page.get_by_role("spinbutton", name="Target chunks per group")
    expect(order).to_have_value("4")
    for bad in ("", "1", "17", "3.5"):
        order.fill(bad)
        assert not order.evaluate("field => field.checkValidity()")
    order.fill("16")
    expect(page.get_by_role("button", name="Use more chunks per group")).to_be_disabled()
    order.fill("2")
    expect(page.get_by_role("button", name="Use fewer chunks per group")).to_be_disabled()
    order.press("ArrowUp")
    expect(order).to_have_value("3")
    order.fill("6")
    page.get_by_role("button", name="Use more chunks per group").click()
    expect(order).to_have_value("7")
    order.evaluate("field => field.scrollIntoView({block:'center'})")
    view._screenshot(page, "tree-order", "light", (1440, 960), status="Keyboard and stepper adjust tree granularity")
    preview = page.locator("form > details")
    preview.locator("summary").click()
    payload = json.loads(preview.locator("pre").inner_text())
    assert [entry["kind"] for entry in payload["templates"]] == ["knowledge_graph", "tree"]
    settings = payload["templates"][1]["config"]["raptor"]
    assert settings["tree_order"] == 7 and "threshold" not in settings
    assert not any("id" in entry for entry in payload["templates"])
    view._screenshot(page, "preview", "light", (1440, 960), status="Two children, public payload only")
    with page.expect_response(lambda r: r.request.method == "POST" and urlsplit(r.url).path == GROUP_PATH) as response:
        save.click()
    assert response.value.request.post_data_json == payload
    body = response.value.json()
    assert body["code"] == 0
    key = body["data"]["id"]
    before = _read(env, key)
    assert [child["name"] for child in before] == ["Project graph", "Tree — RAPTOR-based document tree"]
    assert before[1]["config"]["raptor"] == settings
    title = page.get_by_role("button", name="Field notes", exact=True)
    expect(title).to_be_visible()
    view._screenshot(page, "catalog", "light", (1440, 960), status="Group alongside an agent and a data pipeline")
    page.locator('button[aria-label="List view"]').click()
    expect(page.locator('[data-slot="resource-row"]')).to_have_count(3)
    view._screenshot(page, "rows", "light", (1440, 960), status="Mixed catalog in list view")
    page.get_by_role("button", name="Field notes", exact=True).click()
    expect(page.get_by_label("Group name", exact=True)).to_have_value("Field notes")
    assert urlsplit(page.url).path == "/agents/compilation/" + key
    page.reload()
    expect(page.get_by_label("Group name", exact=True)).to_have_value("Field notes")
    save.click()
    expect(order).to_have_value("7")
    page.get_by_label("Template name", exact=True).first.fill("Field graph")
    with page.expect_response(lambda r: r.request.method == "PUT" and urlsplit(r.url).path == GROUP_PATH + "/" + key) as update:
        save.click()
    assert update.value.json()["code"] == 0
    expect(title).to_be_visible()
    after = _read(env, key)
    assert [child["id"] for child in after] == [child["id"] for child in before]
    assert after[0]["name"] == "Field graph" and after[1] == before[1]
    return key


def _mobile(page: Page, view: WebAcceptance, env: dict[str, Any], key: str, errors: list[str]) -> None:
    source = f"?type={TYPE}&sort=name"
    with page.expect_response(lambda r: urlsplit(r.url).path == "/api/v1/agents" and parse_qs(urlsplit(r.url).query).get("canvas_category") == [TYPE]) as filtered:
        page.goto(view.web_base + "/agents" + source, wait_until="networkidle")
    catalog = filtered.value.json()["data"]["canvas"]
    assert [(row["type"], row["id"]) for row in catalog] == [(TYPE, key)]
    title = page.get_by_role("button", name="Field notes", exact=True)
    title.click()
    name = page.get_by_label("模板组名称", exact=True)
    expect(name).to_have_value("Field notes")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    view._screenshot(page, "editor", "dark", (390, 844), status="Scoped detail on a narrow viewport")
    page.locator("form:has([aria-current=step]) button[type=submit]").click()
    order = page.get_by_role("spinbutton", name="每组目标分块数")
    expect(order).to_have_value("7")
    page.get_by_role("button", name="减少每组分块数").click()
    expect(order).to_have_value("6")
    order.evaluate("field => field.scrollIntoView({block:'center'})")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    view._screenshot(page, "tree-order-mobile", "dark", (390, 844), status="Unsaved granularity on narrow display")
    page.get_by_role("button", name="取消", exact=True).click()
    assert _read(env, key)[1]["config"]["raptor"]["tree_order"] == 7
    expect(title).to_be_visible()
    assert urlsplit(page.url).path == "/agents" and urlsplit(page.url).query == source[1:]
    remove = page.get_by_role("button", name="删除模板组“Field notes”", exact=True)
    remove.click()
    dialog = page.get_by_role("alertdialog")
    expect(dialog).to_contain_text("Field notes")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    assert len(_read(env, key)) == 2
    owner = env["owners"][0]
    kb = uuid4().hex
    with Session(env["engine"]) as db:
        db.add(Knowledgebase(id=kb, name="Linked", tenant_id=owner, created_by=owner, embd_id="", status="1", parser_config={"compilation_template_group_id": [key]}))
        db.commit()
    remove.click()
    confirm = dialog.get_by_role("button", name="删除", exact=True)
    with page.expect_response(lambda r: r.request.method == "DELETE") as blocked:
        confirm.click()
    rejected = blocked.value.json()["code"]
    assert rejected != 0 and errors == [f"Business error [{rejected}]: {GROUP_PATH}/{key}"], errors
    errors.clear()
    expect(dialog.get_by_role("alert")).to_contain_text("取消关联")
    view._screenshot(page, "blocked", "dark", (390, 844), status="A real knowledge base reference prevents deletion")
    assert len(_read(env, key)) == 2
    with Session(env["engine"]) as db:
        dataset = db.get(Knowledgebase, kb)
        assert dataset is not None
        dataset.parser_config = {}
        db.commit()
    with page.expect_response(lambda r: r.request.method == "DELETE") as deleted:
        confirm.click()
    assert urlsplit(deleted.value.url).path == GROUP_PATH + "/" + key and deleted.value.json()["code"] == 0
    expect(dialog).to_be_hidden()
    expect(title).to_have_count(0)
    with Session(env["engine"]) as db:
        assert db.get(CompilationTemplateGroup, key) is None
        assert len(db.scalars(select(UserCanvas.id)).all()) == 2


def test_compilation_editor_and_mixed_catalog(tmp_path: Path) -> None:
    evidence = Path(os.environ.get("AGENT_RELEASE_EVIDENCE", str(tmp_path))) / "agent-compilation"
    report = Evidence(evidence, mode="full")
    with scratch_database(tmp_path) as engine, tags_http_api(engine, evidence) as env:
        seed_agent(env, title="Assistant")
        seed_agent(env, title="Warehouse", category="dataflow_canvas")
        api = ProductAPI(env["base"], env["jwts"][0], uuid4().hex)
        report.secrets.extend(env["jwts"])
        calls: list[tuple[str, str]] = []
        try:
            with product_web_server(env["base"], report) as web, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
                view = WebAcceptance(api, report, web, lambda: None)
                for theme, size, locale in [("light", (1440, 960), "en-US"), ("dark", (390, 844), "zh-CN")]:
                    errors: list[str] = []
                    with view._context(browser, theme, size, errors) as context:
                        context.add_init_script(f"localStorage.setItem('i18n_language', '{locale}');")
                        context.route("https://fonts.googleapis.com/**", lambda r: r.fulfill(status=200, content_type="text/css", body=""))
                        page = context.new_page()
                        view._observe(page, errors, [])
                        page.on("request", lambda req: calls.append((req.method, urlsplit(req.url).path)))
                        if theme == "light":
                            key = _desktop(page, view, env)
                        else:
                            _mobile(page, view, env, key, errors)
            assert not any(path == "/api/v1/agents/" + key or (path == "/api/v1/agents" and method != "GET") for method, path in calls)
            assert [method for method, path in calls if path.startswith(GROUP_PATH) and method != "GET"] == ["POST", "PUT", "DELETE", "DELETE"]
            report.completed = True
        finally:
            api.session.close()
            report.contact_sheets()
            report.save()
