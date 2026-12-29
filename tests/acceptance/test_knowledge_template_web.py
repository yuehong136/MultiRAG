"""Exercise template cards, Wiki layouts and semantic rules through the production editor."""

import os
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import Locator, Page, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db.db_models import CompilationTemplateGroup
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.agent_tags import tags_http_api
from tests.support.database import scratch_database
from tests.support.product_acceptance import product_web_server

GROUP = "/api/v1/compilation_template_groups"
EDITOR = "/agents/compilation"
WRITING = "Keep all examples.\n\nUse a section per result.\n\nCite the source."
PAGE = "# Observations\n\n    sample()\n\n## Sources"
RULES = "Keep footnotes with their paragraph.\n\nPreserve headings."


def _next(page: Page) -> Locator:
    return page.locator("form:has([aria-current=step]) button[type=submit]")


def _save(page: Page, env: dict[str, Any], key: str = "") -> tuple[str, dict[str, Any]]:
    path = f"{GROUP}/{key}" if key else GROUP
    with page.expect_response(lambda r: r.request.method == ("PUT" if key else "POST") and urlsplit(r.url).path == path) as response:
        _next(page).click()
    saved = response.value.json()
    assert saved["code"] == 0
    group = saved["data"]
    assert not key or key == group["id"]
    posted = response.value.request.post_data_json["templates"][0]
    with Session(env["engine"]) as db:
        record = db.get(CompilationTemplateGroup, group["id"])
        assert record and record.tenant_id == env["owners"][0]
        assert record.templates == group["templates"] and len(record.templates) == 1
        assert record.templates[0]["config"] == posted["config"]
    expect(page.get_by_role("button", name=group["name"], exact=True)).to_be_visible()
    return group["id"], group["templates"][0]


def _center(locator: Locator) -> None:
    locator.evaluate("el => el.scrollIntoView({block:'center',behavior:'instant'})")


def _layout(page: Page, view: WebAcceptance, env: dict[str, Any]) -> str:
    view._navigate(page, EDITOR)
    page.get_by_label("Group name", exact=True).fill("Lab notebook")
    _next(page).click()
    page.get_by_role("checkbox", name="Wiki", exact=True).click()
    expect(page.get_by_role("switch")).to_have_count(0)
    for title, first, second in [("Claims", "Statement", "Subject"), ("Concepts", "Definition excerpt", "Term")]:
        section = page.locator("details").filter(has=page.locator("summary", has_text=title))
        section.locator("summary").click()
        rows = section.locator("fieldset")
        initial = rows.first.get_by_role("textbox", name=first, exact=True).input_value()
        section.get_by_role("button", name="Add field").click()
        item = rows.nth(1)
        expect(item.get_by_role("textbox", name=first, exact=True)).to_be_focused()
        item.get_by_role("textbox", name=first, exact=True).fill("Evidence from a source. " * 17)
        item.get_by_role("textbox", name=second, exact=True).fill("Field test")
        expect(item.locator("legend [title]")).to_have_attribute("title", "Evidence from a source. " * 17)
        expect(item.locator("p")).to_have_text("Field test")
        rows.first.get_by_role("button", name="Remove field").click()
        expect(rows.first.get_by_role("textbox", name=first, exact=True)).to_be_focused()
        rows.first.get_by_role("textbox", name=first, exact=True).fill("Revised " + title)
        section.get_by_role("combobox").click()
        page.get_by_role("option").first.click()
        expect(rows.nth(1).get_by_role("textbox", name=first, exact=True)).to_have_value(initial)
        _center(rows.first.locator("legend"))
        if title == "Concepts":
            view._screenshot(page, "concepts", "light", (1440, 960), status="Concept titles, terms and editable definitions")
        section.locator("summary").click()
    _next(page).click()
    instruction = page.get_by_label("Writing instructions", exact=True)
    example = page.get_by_label("Page structure example", exact=True)
    initial_values = instruction.input_value(), example.input_value()
    page.get_by_role("combobox", name="Wiki layout").click()
    page.get_by_role("option", name="Engineering documentation").click()
    page.get_by_role("button", name="Replace example and guidance").click()
    expect(instruction).not_to_have_value(initial_values[0])
    expect(example).not_to_have_value(initial_values[1])
    page.get_by_role("button", name="Undo", exact=True).click()
    expect(instruction).to_have_value(initial_values[0])
    expect(example).to_have_value(initial_values[1])
    instruction.fill(WRITING)
    example.fill(PAGE)
    toggle = page.get_by_role("checkbox", name="Use this layout")
    toggle.press("Space")
    expect(instruction).to_be_disabled()
    toggle.press("Space")
    expect(instruction).to_have_value(WRITING)
    expect(example).to_have_value(PAGE)
    expect(instruction).to_have_css("resize", "vertical")
    _center(instruction)
    box = instruction.bounding_box()
    assert box and box["height"] >= 8 * instruction.evaluate("el => parseFloat(getComputedStyle(el).lineHeight)")
    y = example.evaluate("el => el.getBoundingClientRect().y")
    x = box["x"] + box["width"] - 5
    bottom = box["y"] + box["height"] - 5
    page.mouse.move(x, bottom)
    page.mouse.down()
    page.mouse.move(x, bottom + 72, steps=8)
    page.mouse.up()
    assert instruction.evaluate("el => el.getBoundingClientRect().height") > box["height"] + 40
    assert example.evaluate("el => el.getBoundingClientRect().y") > y + 40
    view._screenshot(page, "wiki", "light", (1440, 960), status="Independent resizable writing instructions and sample page")
    key, child = _save(page, env)
    cfg = child["config"]
    assert cfg["instruction"] == WRITING and cfg["example"] == PAGE and "page_example" not in cfg
    assert cfg["claim"]["fields"][0] == {"statement": "Revised Claims", "subject": "Field test"}
    assert cfg["concept"]["fields"][0] == {"definition_excerpt": "Revised Concepts", "term": "Field test"}
    view._navigate(page, f"{EDITOR}/{key}")
    _next(page).click()
    page.locator("summary", has_text="Concepts").click()
    expect(page.get_by_role("textbox", name="Definition excerpt", exact=True).first).to_have_value("Revised Concepts")
    _next(page).click()
    expect(instruction).to_have_value(WRITING)
    expect(example).to_have_value(PAGE)
    instruction.fill(WRITING + "\n\nNext revision")
    _, updated = _save(page, env, key)
    assert updated["id"] == child["id"] and updated["config"] == {**cfg, "instruction": WRITING + "\n\nNext revision"}
    return key


def _semantic(page: Page, view: WebAcceptance, env: dict[str, Any]) -> str:
    view._navigate(page, EDITOR)
    page.get_by_label("Group name", exact=True).fill("Topics")
    _next(page).click()
    page.get_by_role("checkbox", name="Knowledge graph", exact=True).click()
    switch = page.get_by_role("switch", name="Group passages by topic")
    expect(switch).not_to_be_checked()
    switch.press("Space")
    rules = page.get_by_role("textbox", name="Grouping instructions")
    assert "adjacent" in rules.input_value()
    rules.fill(RULES)
    switch.click()
    expect(rules).to_have_count(0)
    switch.click()
    expect(rules).to_have_value(RULES)
    _center(rules)
    view._screenshot(page, "semantic", "light", (1440, 960), status="Grouping rules stay separate from extraction rules")
    key, child = _save(page, env)
    assert child["config"]["rechunk"] is True and child["config"]["rechunk_rules"] == RULES
    return key


def _mobile(page: Page, view: WebAcceptance, key: str, graph: str, locale: str) -> None:
    view._navigate(page, f"{EDITOR}/{key}")
    _next(page).click()
    _next(page).click()
    instruction = page.locator('textarea[id$="-instruction"]')
    expect(instruction).to_have_value(WRITING + "\n\nNext revision")
    expect(page.get_by_role("combobox")).to_be_visible()
    page.wait_for_load_state("networkidle")
    _center(instruction)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    view._screenshot(page, "wiki-" + locale, "dark", (390, 844), status="Multiline instructions on mobile")
    view._navigate(page, f"{EDITOR}/{graph}")
    _next(page).click()
    toggle = page.get_by_role("switch")
    expect(toggle).to_be_checked()
    expect(toggle).to_have_accessible_name("按主题合并相邻片段" if locale == "zh-CN" else "주제별로 인접한 문단 묶기")
    rules = page.locator('textarea[rows="6"]')
    expect(rules).to_have_value(RULES)
    page.wait_for_load_state("networkidle")
    _center(rules)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    view._screenshot(page, "semantic-" + locale, "dark", (390, 844), status="Mobile semantic rules and translated switch label")


def test_knowledge_template_editor(tmp_path: Path) -> None:
    evidence = Path(os.environ.get("AGENT_RELEASE_EVIDENCE", str(tmp_path))) / "knowledge-template"
    report = Evidence(evidence, mode="full")
    with scratch_database(tmp_path) as engine, tags_http_api(engine, evidence) as env:
        api = ProductAPI(env["base"], env["jwts"][0], uuid4().hex)
        report.secrets.extend(env["jwts"])
        try:
            with product_web_server(env["base"], report) as web, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
                view = WebAcceptance(api, report, web, lambda: None)
                profiles: list[tuple[Literal["light", "dark"], tuple[int, int], str]] = [("light", (1440, 960), "en-US"), ("dark", (390, 844), "zh-CN"), ("dark", (390, 844), "ko-KR")]
                for theme, size, locale in profiles:
                    errors: list[str] = []
                    with view._context(browser, theme, size, errors) as context:
                        context.add_init_script(f"localStorage.setItem('i18n_language', '{locale}');")
                        context.route("https://fonts.googleapis.com/**", lambda r: r.fulfill(status=200, content_type="text/css", body=""))
                        page = context.new_page()
                        page.set_default_timeout(9000)
                        view._observe(page, errors, [])
                        try:
                            if theme == "light":
                                key = _layout(page, view, env)
                                graph = _semantic(page, view, env)
                            else:
                                _mobile(page, view, key, graph, locale)
                            assert not errors
                        except BaseException:
                            view._screenshot(page, "editor-error", theme, size, status="Last state before failure")
                            raise
            report.completed = True
        finally:
            api.session.close()
            report.contact_sheets()
            report.save()
