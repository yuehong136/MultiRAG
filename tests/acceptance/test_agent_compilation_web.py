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

GROUP_PATH = "/api/v1/compilation-template-groups"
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
    threshold = page.get_by_role("spinbutton", name="Split percentile")
    ratio = page.get_by_role("spinbutton", name="Group ratio limit")
    budget = page.get_by_role("spinbutton", name="Maximum summary tokens")
    expect(threshold).to_have_value("0.3")
    expect(ratio).to_have_value("0.5")
    expect(budget).to_have_value("512")
    for control, invalid, value in ((threshold, ("", "-0.01", "1.01"), "0"), (ratio, ("", "-1", "1.5"), "0.75"), (budget, ("", "511", "512.3", "2049"), "1024")):
        for bad in invalid:
            control.fill(bad)
            assert not control.evaluate("field => field.checkValidity()")
            save.click()
            expect(control).to_be_focused()
        control.fill(value)
    threshold_slider = page.get_by_role("slider", name="Split percentile")
    threshold_slider.press("ArrowRight")
    expect(threshold).to_have_value("0.01")
    threshold_slider.press("ArrowLeft")
    expect(threshold).to_have_value("0")
    expect(save).to_be_enabled()
    ratio.evaluate("field => field.scrollIntoView({block:'center'})")
    view._screenshot(page, "tree-clustering", "light", (1440, 960), status="Independent split percentile, level limit and token budget")
    preview = page.locator("form > details")
    preview.locator("summary").click()
    payload = json.loads(preview.locator("pre").inner_text())
    assert [entry["kind"] for entry in payload["templates"]] == ["knowledge_graph", "tree"]
    settings = payload["templates"][1]["config"]["raptor"]
    assert settings["clustering_threshold"] == 0 and settings["clustering_ratio"] == 0.75 and settings["max_token"] == 1024
    assert not {"tree_order", "threshold", "tree_builder", "clustering_method"}.intersection(settings)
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
    expect(threshold).to_have_value("0")
    expect(ratio).to_have_value("0.75")
    expect(budget).to_have_value("1024")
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
    ratio = page.get_by_role("spinbutton", name="分组比例上限")
    expect(ratio).to_have_value("0.75")
    expect(page.get_by_role("spinbutton", name="切分分位数")).to_have_value("0")
    page.get_by_role("slider", name="分组比例上限").press("ArrowLeft")
    expect(ratio).to_have_value("0.74")
    ratio.evaluate("field => field.scrollIntoView({block:'center'})")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    view._screenshot(page, "tree-clustering-mobile", "dark", (390, 844), status="Unsaved ratio on narrow display")
    page.get_by_role("button", name="取消", exact=True).click()
    assert _read(env, key)[1]["config"]["raptor"]["clustering_ratio"] == 0.75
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


def _compiler_canvas(env: dict[str, Any]) -> str:
    canvas_id = seed_agent(env, title=f"Research files {uuid4().hex[:8]}", category="dataflow_canvas")
    params = {"llm_id": "", "outputs": {"chunks": {"type": "Array<Object>", "value": []}}}
    node = "Compiler:notes"
    with Session(env["engine"]) as db:
        canvas = db.get(UserCanvas, canvas_id)
        assert canvas is not None
        canvas.dsl = {
            "components": {
                "File": {"obj": {"component_name": "File", "params": {}}, "downstream": [node], "upstream": []},
                node: {"obj": {"component_name": "Compiler", "params": params}, "downstream": [], "upstream": ["File"]},
            },
            "graph": {
                "nodes": [
                    {"id": "File", "type": "beginNode", "data": {"label": "File", "name": "File", "form": {}}, "position": {"x": 50, "y": 50}},
                    {"id": node, "type": "contextNode", "data": {"label": "Compiler", "name": "Study notes", "form": params}, "position": {"x": 370, "y": 50}},
                ],
                "edges": [{"id": "file-notes", "source": "File", "target": node, "sourceHandle": "start", "targetHandle": "end"}],
            },
            "path": [],
        }
        db.commit()
    return canvas_id


def _create_in_canvas(page: Page, view: WebAcceptance, env: dict[str, Any], canvas_id: str, theme: str, size: tuple[int, int]) -> None:
    wide = theme == "light"
    title = f"Notes {theme}"
    route = f"/agent/{canvas_id}"
    view._navigate(page, route)
    page.locator('[data-id="Compiler:notes"]').click()
    create = page.get_by_role("button", name="New template group" if wide else "新建模板组", exact=True)
    create.focus()
    create.press("Enter")
    dialog = page.get_by_role("dialog").filter(has=page.locator('input[id$="-groupName"]'))
    expect(dialog).to_be_visible()
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    expect(create).to_be_focused()
    create.click()
    expect(dialog).to_be_visible()
    dialog.locator('input[id$="-groupName"]').fill(title)
    dialog.locator('form button[type="submit"]').click()
    editor = page.get_by_role("dialog").filter(has=page.locator("form:has([aria-current=step])"))
    expect(editor.get_by_role("checkbox", name="Wiki", exact=True)).to_have_count(0)
    editor.get_by_role("checkbox").first.click()
    expect(editor.locator('form button[type="submit"]')).to_be_enabled()
    assert editor.evaluate("(node) => node.scrollWidth <= node.clientWidth + 1")
    view._screenshot(page, "in-canvas", theme, size, status="File templates in the active compiler")
    with page.expect_response(lambda item: item.request.method == "POST" and urlsplit(item.url).path == GROUP_PATH) as response:
        editor.locator('form button[type="submit"]').click()
    key = response.value.json()["data"]["id"]
    assert _read(env, key)
    expect(editor).not_to_be_visible()
    expect(create).to_be_focused()
    expect(page.get_by_role("combobox").filter(has_text=title)).to_be_visible()
    assert urlsplit(page.url).path == route
    view._screenshot(page, "selected", theme, size, status="Created group selected without leaving the canvas")
    with Session(env["engine"]) as db:
        saved = db.get(UserCanvas, canvas_id)
        assert saved is not None
        assert "compilation_template_group_ids" not in saved.dsl["components"]["Compiler:notes"]["obj"]["params"]

    fields = {"compilation_template_group_id", "compilation_template_id", "builtin_compiler_id"}

    def save(field: str, identity: str) -> None:
        with page.expect_response(lambda item: item.request.method == "PUT" and urlsplit(item.url).path.endswith("/agents/" + canvas_id)) as update:
            page.get_by_role("button", name="Save", exact=True).first.click()
        receipt = update.value.json()
        assert update.value.status == 200 and receipt["retcode"] == 0 and receipt["data"]["update_time"] > 0
        payload = update.value.request.post_data_json
        wire_dsl = json.loads(payload["dsl"])
        assert "compilation_template_group_ids" not in payload["dsl"]
        with Session(env["engine"]) as db:
            saved = db.get(UserCanvas, canvas_id)
            assert saved is not None
            saved_dsl = saved.dsl
        for definition in (wire_dsl, saved_dsl):
            params = definition["components"]["Compiler:notes"]["obj"]["params"]
            mirror = next(node["data"]["form"] for node in definition["graph"]["nodes"] if node["id"] == "Compiler:notes")
            for item in (params, mirror):
                assert fields.intersection(item) == {field} and item[field] == identity
                assert not item.get("llm_id")

    source = page.get_by_role("combobox", name="Compilation source" if wide else "编译来源", exact=True)
    if wide:
        save("compilation_template_group_id", key)
    source.focus()
    source.press("Enter")
    child = _read(env, key)[0]
    single = page.get_by_role("option").filter(has_text=title).filter(has_text=child["name"])
    expect(single).to_be_visible()
    expect(page.get_by_text("Built-in templates" if wide else "内置模板", exact=True)).to_be_visible()
    view._screenshot(page, "sources", theme, size, status="Select one group, a saved template or a built-in")
    single.click()
    expect(source).to_contain_text(child["name"])
    if wide:
        save("compilation_template_id", child["id"])
        source.click()
        page.get_by_role("option").filter(has_text="Tree — RAPTOR-based document tree").last.click()
        expect(source).to_contain_text("Tree — RAPTOR-based document tree")
        save("builtin_compiler_id", "tree")
        page.reload()
        page.locator('[data-id="Compiler:notes"]').click()
        expect(source).to_contain_text("Tree — RAPTOR-based document tree")
        view._screenshot(page, "reopened", theme, size, status="Reopened built-in tree with inherited model")


def test_create_file_group_inside_pipeline(tmp_path: Path) -> None:
    evidence = Path(os.environ.get("AGENT_RELEASE_EVIDENCE", str(tmp_path))) / "compiler-groups"
    report = Evidence(evidence, mode="full")
    with scratch_database(tmp_path) as engine, tags_http_api(engine, evidence) as env:
        api = ProductAPI(env["base"], env["jwts"][0], uuid4().hex)
        report.secrets.extend(env["jwts"])
        try:
            with product_web_server(env["base"], report) as web, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
                view = WebAcceptance(api, report, web, lambda: None)
                for theme, size, locale in [("light", (1440, 960), "en-US"), ("dark", (390, 844), "zh-CN"), ("dark", (390, 844), "ko-KR")]:
                    errors: list[str] = []
                    canvas_id = _compiler_canvas(env)
                    with view._context(browser, theme, size, errors) as context:
                        context.add_init_script(f"localStorage.setItem('i18n_language', '{locale}');")
                        context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                        page = context.new_page()
                        view._observe(page, errors, [])
                        try:
                            if locale == "ko-KR":
                                with Session(env["engine"]) as db:
                                    db.add(
                                        CompilationTemplateGroup(
                                            id=uuid4().hex,
                                            tenant_id=env["owners"][0],
                                            name="연구 문서와 문헌을 정리하는 지식 그래프 템플릿 그룹의 긴 이름",
                                            scope="file",
                                            templates=[{"id": uuid4().hex, "kind": "tree", "name": "문서 요약", "config": {}}],
                                        )
                                    )
                                    db.commit()
                                view._navigate(page, f"/agent/{canvas_id}")
                                page.locator('[data-id="Compiler:notes"]').click()
                                trigger = page.get_by_role("combobox", name="컴파일 소스", exact=True)
                                trigger.press("Enter")
                                option = page.get_by_role("option").filter(has_text="연구 문서").first
                                expect(option).to_be_visible()
                                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
                                view._screenshot(page, "sources-ko", theme, size, status="Long Korean template and narrow keyboard menu")
                                page.keyboard.press("Escape")
                                expect(trigger).to_be_focused()
                            else:
                                _create_in_canvas(page, view, env, canvas_id, theme, size)
                        except Exception:
                            view._screenshot(page, "failure", theme, size, status="Failed")
                            raise
            report.completed = True
        finally:
            api.session.close()
            report.contact_sheets()
            report.save()


def test_wiki_organization_survives_layout_and_reload(tmp_path: Path) -> None:
    evidence = Path(os.environ.get("AGENT_RELEASE_EVIDENCE", str(tmp_path))) / "wiki-organization"
    report = Evidence(evidence, mode="full")
    with scratch_database(tmp_path) as engine, tags_http_api(engine, evidence) as env:
        api = ProductAPI(env["base"], env["jwts"][0], uuid4().hex)
        report.secrets.extend(env["jwts"])
        writes: list[str] = []
        key = ""
        try:
            with product_web_server(env["base"], report) as web, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
                view = WebAcceptance(api, report, web, lambda: None)
                for theme, size, locale in [("light", (1440, 960), "en-US"), ("dark", (390, 844), "zh-CN")]:
                    errors: list[str] = []
                    with view._context(browser, theme, size, errors) as context:
                        context.add_init_script(f"localStorage.setItem('i18n_language', '{locale}');")
                        context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                        page = context.new_page()
                        view._observe(page, errors, [])
                        page.on("request", lambda req: writes.append(req.method) if req.method != "GET" and urlsplit(req.url).path.startswith(GROUP_PATH) else None)
                        creating = not key
                        view._navigate(page, "/agents/compilation" + ("" if creating else "/" + key))
                        next_step = page.locator("form:has([aria-current=step]) button[type=submit]")
                        if creating:
                            page.get_by_label("Group name", exact=True).fill("Atlas")
                        next_step.click()
                        if creating:
                            page.get_by_role("checkbox", name="Wiki", exact=True).click()
                        next_step.click()
                        entity = page.get_by_role("radio", name="By entity" if creating else "按实体", exact=True)
                        topic = page.get_by_role("radio", name="By topic" if creating else "按主题", exact=True)
                        current, target = (entity, topic) if creating else (topic, entity)
                        expect(current).to_be_checked()
                        current.press("ArrowRight" if creating else "ArrowLeft")
                        expect(target).to_be_checked()
                        if creating:
                            page.get_by_role("combobox").click()
                            page.get_by_role("option").first.click()
                            page.get_by_role("button", name="Replace example and guidance").click()
                            expect(topic).to_be_checked()
                            page.get_by_role("button", name="Undo", exact=True).click()
                            expect(topic).to_be_checked()
                            page.get_by_label("Writing instructions", exact=True).fill("Keep source names")
                        else:
                            expect(page.get_by_text("下次生成百科时", exact=False)).to_be_visible()
                            expect(page.get_by_label("写作说明", exact=True)).to_have_value("Keep source names")
                        target.evaluate("el => el.scrollIntoView({block:'center'})")
                        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                        view._screenshot(page, "wiki-mode", theme, size, status="Wiki organization and writing layout")
                        method = "POST" if creating else "PUT"
                        url = GROUP_PATH if creating else GROUP_PATH + "/" + key
                        with page.expect_response(lambda r: r.request.method == method and urlsplit(r.url).path == url) as response:
                            next_step.click()
                        config = response.value.request.post_data_json["templates"][0]["config"]
                        assert config["mode"] == ("topic" if creating else "entity")
                        assert "plan" not in config and config["instruction"] == "Keep source names"
                        result = response.value.json()
                        assert result["code"] == 0 and result["data"]["templates"][0]["config"]["mode"] == config["mode"]
                        key = result["data"]["id"]
                        expect(page.get_by_role("button", name="Atlas", exact=True)).to_be_visible()
                        assert _read(env, key)[0]["config"]["mode"] == config["mode"]
                        view._navigate(page, "/agents/compilation/" + key)
                        next_step.click()
                        next_step.click()
                        expect(target).to_be_checked()
                        assert not errors
            assert writes == ["POST", "PUT"]
            report.completed = True
        finally:
            api.session.close()
            report.contact_sheets()
            report.save()
