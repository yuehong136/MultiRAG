"""Build, inspect, pause and clear dataset structures in the shipped Web consumer."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Page, expect, sync_playwright
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from api import apps
from api.db.db_models import CompilationRow, Document, Knowledgebase, Task
from core.utils.compilation_index import CompilationIndex
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.dataset_search_http import search_api as search_api
from tests.support.dataset_structure import consume, graph, index_request, parts
from tests.support.dataset_structure import structures as structures
from tests.support.product_acceptance import product_web_server
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api

Data = dict[str, Any]
SOURCE = b"West: availability dataset regression"


def _select(page: Page, label: str, name: str) -> None:
    page.get_by_role("combobox", name=label, exact=True).click()
    page.get_by_role("dialog", name=label, exact=True).get_by_text(name, exact=True).click()


def _run(env: Data, page: Page, job: str, label: str) -> str:
    with page.expect_response(lambda r: r.request.method == "POST" and urlsplit(r.url).path.endswith("/index")) as sent:
        page.get_by_role("button", name=label, exact=True).click()
    response = sent.value
    assert parse_qs(urlsplit(response.url).query) == {"type": [job]}
    assert response.status == 200 and response.json()["code"] == 0, response.status
    task_id = response.json()["data"]["task_id"]
    env["task_ids"].append(task_id)
    with Session(env["engine"]) as db:
        assert getattr(db.get(Knowledgebase, env["dataset"]), f"{job}_task_id") == task_id
        assert db.get(Task, task_id).task_type == job
    return task_id


def _documents(page: Page, env: Data, view: WebAcceptance) -> None:
    """The documents page builds the graph that the compilation page shows."""
    route = f"/knowledge/{env['dataset']}/documents"
    view._navigate(page, route)
    page.get_by_role("button", name="Generate", exact=True).click()
    with page.expect_response(lambda r: r.request.method == "POST" and urlsplit(r.url).path.endswith("/index")) as sent:
        page.get_by_role("group", name="Knowledge graph", exact=True).get_by_role("button", name="Start generation", exact=True).click()
    assert parse_qs(urlsplit(sent.value.url).query) == {"type": ["graph"]} and sent.value.json()["code"] == 0
    task_id = sent.value.json()["data"]["task_id"]
    env["task_ids"].append(task_id)
    with Session(env["engine"]) as db:
        assert db.get_one(Knowledgebase, env["dataset"]).structure_graph_task_id == task_id
        assert db.get_one(Task, task_id).task_type == "structure_graph"
    expect(page.get_by_role("button", name="Stop task", exact=True).first).to_be_visible()
    view._screenshot(page, "documents-running", "light", (1400, 960), status="Graph build started from the documents page")
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(consume, env).result(timeout=90)
    assert len(parts(env)) == 10
    page.reload(wait_until="networkidle")
    page.get_by_role("button", name="Generate", exact=True).click()
    result = page.get_by_role("link", name="View result", exact=True)
    expect(result).to_be_visible(timeout=18000)
    view._screenshot(page, "documents-completed", "light", (1400, 960), status="Completed graph links to its result")
    result.click()
    expect(page.get_by_role("combobox", name="Template name")).to_be_visible(timeout=18000)
    assert urlsplit(page.url).path == f"/knowledge/{env['dataset']}/compilation"
    view._navigate(page, route)
    page.get_by_role("button", name="Generate", exact=True).click()
    page.get_by_role("button", name="Delete generated result", exact=True).click()
    with page.expect_response(lambda r: r.request.method == "DELETE" and urlsplit(r.url).path.endswith("/index")) as cleared:
        page.get_by_role("alertdialog").get_by_role("button", name="Delete", exact=True).click()
    assert parse_qs(urlsplit(cleared.value.url).query)["type"] == ["graph"] and cleared.value.json()["code"] == 0
    assert not parts(env) and index_request(env, "GET", "graph") == {}
    expect(page.get_by_role("link", name="View result", exact=True)).to_have_count(0)


def _desktop(page: Page, env: Data, view: WebAcceptance, errors: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    view._navigate(page, f"/knowledge/{env['dataset']}/compilation")
    page.get_by_role("radio", name="Structures", exact=True).click()
    expect(page.get_by_text("Compile a document", exact=False)).to_be_visible(timeout=15000)
    with Session(env["engine"]) as db:
        doc = db.get_one(Document, env["doc"])
        original = doc.parser_config
        doc.parser_config = {**original, "compilation_template_group_id": [env["group_id"]]}
        db.commit()
    panel = page.locator('[data-scroll-root="dataset-structures"]')
    with page.expect_response(lambda r: urlsplit(r.url).path.endswith("/artifacts/alteration")) as delta:
        panel.get_by_role("button", name="Refresh", exact=True).click()
    assert parse_qs(urlsplit(delta.value.url).query) == {"kind": ["graph"]}
    assert delta.value.json()["data"]["newly_uploaded_doc_ids"] == [env["doc"]]
    expect(panel.get_by_text("Documents added 1 · Removed 0")).to_be_visible()
    expect(panel.get_by_text("Document preview.", exact=False)).to_be_visible()
    expect(panel.get_by_role("button", name="Delete results", exact=True)).to_have_count(0)
    _select(page, "Find a node", "West")
    expect(panel.locator('a[href*="/chunks"]')).to_have_count(1)
    expect(panel.get_by_text("Loading page", exact=True)).to_have_count(0)
    view._screenshot(page, "preview", "light", (1400, 960), status="One document source and preview")
    with Session(env["engine"]) as db:
        db.get_one(Document, env["doc"]).parser_config = original
        db.commit()
    task = _run(env, page, "structure", "Generate all types")
    expect(page.get_by_role("button", name="Stop", exact=True)).to_be_visible()
    panel.get_by_role("button", name="View log").click()
    log = page.get_by_role("dialog", name="Compilation log")
    expect(log.get_by_text("Request submitted")).to_be_visible()
    view._screenshot(page, "running-log", "light", (1400, 960), status="Open the active structure build log")
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(consume, env).result(timeout=90)
    expect(log.get_by_text("100%", exact=True).first).to_be_visible(timeout=18000)
    page.keyboard.press("Escape")
    expect(log).to_have_count(0)
    panel.get_by_role("button", name="View log").click()
    expect(log.get_by_text("100%", exact=True).first).to_be_visible()
    page.keyboard.press("Escape")
    expect(panel.get_by_text("Documents added", exact=False)).to_have_count(0)
    assert index_request(env, "GET", "structure")["progress"] == 1
    with Session(env["engine"]) as db:
        assert db.get(Task, task).progress == 1
        published = list(db.scalars(select(CompilationRow.payload).where(CompilationRow.kb_id == env["dataset"], CompilationRow.domain == "structure_kb")))
        assert len({row["compilation_template_ids"][0] for row in published}) == 6
        assert all(row["scope_kwd"] == "dataset" for row in published)
        assert len(published) == 30 and parts(env) == {key for m in published for key in m["parts"]}
    expect(page.get_by_role("combobox", name="Template name")).to_be_visible(timeout=18000)
    _select(page, "Template name", "Stars")
    _select(page, "Find a node", "Stars")
    links = page.locator('[data-scroll-root="dataset-structures"] a[href*="/chunks"]')
    expect(links).to_have_count(2)
    assert {link.get_attribute("href") for link in links.all()} == {f"/knowledge/{env['dataset']}/documents/{doc}/chunks" for doc in env["documents"]}
    expect(links.filter(has_text="second.txt")).to_have_count(1)
    view._screenshot(page, "sources", "light", (1400, 960), status="Template-specific graph and two source documents")
    read = CompilationIndex.read
    with monkeypatch.context() as fault:

        def unavailable(index: CompilationIndex, manifests: list[Data]) -> list[Data]:
            if index.kb_id == env["dataset"] and any(item.get("scope_kwd") == "dataset" for item in manifests):
                raise RuntimeError("dataset graph unavailable")
            return read(index, manifests)

        fault.setattr(CompilationIndex, "read", unavailable)
        # Fault a single explicit refresh. Development-mode remounts on reload
        # can send a second request before React Query cancels the first.
        with page.expect_response(lambda r: urlsplit(r.url).path.endswith("/artifacts/structure")) as failed:
            page.locator('[data-scroll-root="dataset-structures"]').get_by_role("button", name="Refresh", exact=True).click()
        assert failed.value.status == 503
        retry = page.get_by_role("button", name="Retry", exact=True)
        expect(retry).to_be_visible()
        assert errors == [f"HTTP 503: /api/v1/datasets/{env['dataset']}/artifacts/structure"], errors
        errors.clear()
        expect(page.get_by_role("button", name="Delete results", exact=True)).to_have_count(0)
    retry.click()
    expect(page.get_by_role("combobox", name="Template name")).to_contain_text("Stars")
    search = page.get_by_role("search", name="Search graph")
    search.get_by_role("searchbox").fill("  tar  ")
    with page.expect_response(lambda r: "keywords=tar" in r.url) as filtered:
        search.get_by_role("searchbox").press("Enter")
    (focused,) = filtered.value.json()["data"]["templates"]
    assert focused["template_name"] == "Stars" and {e["name"] for e in focused["entities"]} == {"East", "West", "Stars"}
    expect(page.get_by_role("heading", name="Stars", exact=True)).to_be_visible()
    _select(page, "Find a node", "Stars")
    expect(links).to_have_count(2)
    view._screenshot(page, "focused", "light", (1400, 960), status="Partial query focuses one template and preserves both source links")
    search.get_by_role("button", name="Back to overview").click()
    expect(page.get_by_role("combobox", name="Template name")).to_contain_text("Stars")
    prior = parts(env)
    second = env["documents"][1]
    with Session(env["engine"]) as db:
        db.get_one(Document, second).status = "0"
        db.commit()
    try:
        panel.get_by_role("button", name="Refresh", exact=True).click()
        expect(panel.get_by_text("Documents added 0 · Removed 1")).to_be_visible()
        expect(panel.get_by_role("button", name="Update", exact=True)).to_be_enabled()
        view._screenshot(page, "changed", "light", (1400, 960), status="Update just this graph after a removal")
        pending = _run(env, page, "structure_graph", "Update")
    finally:
        with Session(env["engine"]) as db:
            db.get_one(Document, second).status = "1"
            db.commit()
    with page.expect_response(lambda r: r.request.method == "DELETE") as stop:
        page.get_by_role("button", name="Stop", exact=True).click()
    assert parse_qs(urlsplit(stop.value.url).query) == {"type": ["structure_graph"], "task_id": [pending], "wipe": ["false"]}
    assert stop.value.json()["code"] == 0 and parts(env) == prior
    assert index_request(env, "GET", "structure_graph")["progress"] < 0
    expect(page.get_by_role("button", name="Delete results", exact=True)).to_be_enabled()

    # Follow an actual citation. A graph row must never appear in the source chunk editor.
    _select(page, "Find a node", "Stars")
    expect(links).to_have_count(2)
    route = f"/documents/{env['doc']}/chunks"
    with (
        page.expect_response(lambda r: r.request.method == "GET" and urlsplit(r.url).path == f"/api/v1/datasets/{env['dataset']}{route}") as opened,
        page.expect_response(lambda r: r.request.method == "GET" and urlsplit(r.url).path == f"/api/v1/documents/{env['doc']}/preview" and r.status == 200) as preview,
    ):
        links.filter(has_text="doc.txt").click()
    assert preview.value.body() == SOURCE
    assert urlsplit(page.url).path == f"/knowledge/{env['dataset']}{route}"
    assert opened.value.status == 200 and opened.value.json()["code"] == 0
    chunks = opened.value.json()["data"]["chunks"]
    assert any(c["content"] == "availability dataset regression" for c in chunks)
    assert all(c["document_id"] == env["doc"] and not c["id"].startswith("cmp:") for c in chunks)
    expect(page.get_by_text("availability dataset regression", exact=True).first).to_be_visible(timeout=15000)
    view._screenshot(page, "source-editor", "light", (1400, 960), status="Source citation opens the contributing document and excludes compiled rows")


def _mobile(page: Page, env: Data, view: WebAcceptance) -> None:
    view._navigate(page, f"/knowledge/{env['dataset']}/compilation")
    page.get_by_role("radio", name="全库结构", exact=True).click()
    _select(page, "结构类型", "时间线")
    expect(page.get_by_text("Year", exact=True).first).to_be_visible()
    assert parse_qs(urlsplit(page.url).query)["kind"] == ["timeline"]
    search = page.get_by_role("search", name="搜索图谱")
    search.get_by_role("searchbox").fill("Stars")
    search.get_by_role("button", name="搜索图谱").click()
    expect(page.get_by_text("未找到相关节点", exact=False)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    view._screenshot(page, "empty", "dark", (390, 844), status="Timeline excludes the graph template's matching entity")
    search.get_by_role("button", name="返回概览").click()
    expect(page.get_by_text("Year", exact=True).first).to_be_visible()
    view._screenshot(page, "timeline", "dark", (390, 844), status="Narrow timeline and per-type controls")
    template = graph(env, "timeline")["templates"][0]["template_id"]
    page.goto(f"{page.url}&template={template}")
    expect(page.get_by_text("Year", exact=True).first).to_be_visible()
    search.get_by_role("searchbox").fill("Stars")
    search.get_by_role("searchbox").press("Enter")
    expect(page.get_by_text("未找到相关节点", exact=False)).to_be_visible()
    remove = page.get_by_role("button", name="删除成果", exact=True)
    remove.click()
    dialog = page.get_by_role("alertdialog")
    expect(dialog).to_contain_text("时间线")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    assert len(parts(env)) == 30
    expect(search.get_by_role("searchbox")).to_have_value("Stars")
    assert parse_qs(urlsplit(page.url).query)["template"] == [template]
    remove.click()
    with page.expect_response(lambda r: r.request.method == "DELETE") as cleared:
        dialog.get_by_role("button", name="删除成果", exact=True).click()
    assert parse_qs(urlsplit(cleared.value.url).query) == {"type": ["timeline"]}
    assert cleared.value.json()["code"] == 0
    expect(page.get_by_text("先用对应模板编译文档", exact=False)).to_be_visible()
    expect(search.get_by_role("searchbox")).to_have_value("")
    query = parse_qs(urlsplit(page.url).query)
    assert "template" not in query and query["kind"] == ["timeline"]
    assert len(parts(env)) == 25 and not graph(env, "timeline")["templates"]
    assert len(graph(env, "graph")["templates"]) == 2 and len(env["index"].read(env["source"])) == 36
    view._screenshot(page, "cleared", "dark", (390, 844), status="Only the timeline results were deleted")


def test_manage_dataset_structures(structures: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    env = structures
    monkeypatch.setattr(apps, "SessionLocal", sessionmaker(env["engine"], expire_on_commit=False))
    env["journal"].event("reserve-preview-source", dataset=env["dataset"], document=env["doc"], name="doc.txt")
    env["storage_adapter"].put(env["dataset"], "doc.txt", SOURCE)
    assert env["storage_adapter"].get(env["dataset"], "doc.txt") == SOURCE
    with Session(env["engine"]) as db:
        db.get_one(Document, env["doc"]).location = "doc.txt"
        # The documents page offers generation only once something has been parsed.
        db.get_one(Knowledgebase, env["dataset"]).chunk_num = 1
        db.commit()
    client = ProductAPI(env["base"], env["jwt"], env["dataset"])
    report = Evidence(Path(env["record_path"]).parent / "dataset-structure", mode="full")
    report.metadata.update(dataset=env["dataset"], limits=["Controlled parsed document structures, live graph worker, no external model calls"])
    report.secrets.append(env["jwt"])
    report.save()
    try:
        with product_web_server(env["base"], report) as web, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, web, lambda: None)
            for theme, size, locale in [("light", (1400, 960), "en-US"), ("dark", (390, 844), "zh-CN")]:
                errors: list[str] = []
                with view._context(browser, theme, size, errors) as context:
                    context.add_init_script(f"localStorage.setItem('i18n_language', '{locale}');")
                    context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                    page = context.new_page()
                    view._observe(page, errors, [])
                    if theme == "light":
                        _documents(page, env, view)
                        _desktop(page, env, view, errors, monkeypatch)
                    else:
                        _mobile(page, env, view)
                    assert not errors, errors
        report.contact_sheets()
        report.completed = True
        report.save()
    finally:
        client.session.close()
