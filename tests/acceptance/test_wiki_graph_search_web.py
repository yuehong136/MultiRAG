"""Use the product graph toolbar against live, scoped SQL and Milvus publications."""

from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Page, expect, sync_playwright
from sqlalchemy.orm import sessionmaker

from api import apps
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.dataset_search_http import search_api as search_api
from tests.support.product_acceptance import product_web_server
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api
from tests.support.structure_graph_search import graph_sources as graph_sources

Data = dict[str, Any]


def _select(page: Page, label: str, name: str) -> None:
    page.get_by_role("combobox", name=label, exact=True).click()
    page.get_by_role("dialog", name=label, exact=True).get_by_text(name, exact=True).click()


def _wiki(page: Page, env: Data, view: WebAcceptance) -> None:
    view._navigate(page, f"/knowledge/{env['dataset']}/compilation")
    with page.expect_response(lambda r: "top_n=512" in r.url) as initial:
        page.get_by_role("link", name="Topic map", exact=True).click()
    assert parse_qs(urlsplit(initial.value.url).query) == {"top_n": ["512"]}
    assert parse_qs(urlsplit(page.url).query)["view"] == ["graph"]
    search = page.get_by_role("search", name="Search graph")
    search.get_by_role("searchbox").fill("calendar")
    with page.expect_response(lambda r: "keywords=calendar" in r.url) as focus:
        search.get_by_role("searchbox").press("Enter")
    assert [n["name"] for n in focus.value.json()["data"]["entities"]] == ["Rare", "Earth"]
    with page.expect_response(lambda r: "top_n=64" in r.url) as limited:
        _select(page, "Node limit", "64")
    assert parse_qs(urlsplit(limited.value.url).query) == {"top_n": ["64"], "keywords": ["calendar"]}
    _select(page, "Find a node", "Rare")
    expect(page.get_by_role("link", name="Read “Rare”", exact=True)).to_be_visible()
    view._screenshot(page, "focus", "light", (1400, 960), status="Summary search, Wiki page and node limit")
    with page.expect_response(lambda r: "node=" in r.url) as adjacent:
        page.get_by_role("button", name="Show neighbours", exact=True).click()
    assert parse_qs(urlsplit(adjacent.value.url).query) == {"top_n": ["64"], "node": ["concept/rare"]}
    search.get_by_role("button", name="Back to overview").click()
    expect(search.get_by_role("searchbox")).to_have_value("")
    _select(page, "Find a node", "Atlas")
    page.get_by_role("link", name="Read “Atlas”", exact=True).click()
    expect(page.locator("article")).to_contain_text("Atlas article body")
    assert parse_qs(urlsplit(page.url).query)["page"] == ["concept/atlas"]


def _document(page: Page, env: Data, view: WebAcceptance) -> None:
    view._navigate(page, f"/knowledge/{env['dataset']}/compilation")
    page.get_by_role("radio", name="文档与规则", exact=True).click()
    assert parse_qs(urlsplit(page.url).query)["view"] == ["setup"]
    _select(page, "选择文档", "doc.txt")
    search = page.get_by_role("search", name="搜索图谱")
    search.get_by_role("searchbox").fill("Red planet")
    with page.expect_response(lambda r: "/structure/graph?" in r.url and "keywords=" in r.url) as focused:
        search.get_by_role("button", name="搜索图谱").click()
    assert parse_qs(urlsplit(focused.value.url).query) == {"keywords": ["Red planet"]}
    (result,) = focused.value.json()["data"]["templates"]
    assert {n["name"] for n in result["entities"]} == {"Orbit", "Mars", "Phobos"}
    _select(page, "查找节点", "Mars")
    expect(page.get_by_text("Mars entry", exact=True).first).to_be_visible()
    canvas = page.locator('[role="img"] canvas').first
    expect(canvas).to_be_visible()
    page.wait_for_function(
        """() => [...document.querySelectorAll('[role="img"] canvas')].some(canvas => {
      const context = canvas.getContext('2d')
      if (!context || !canvas.width || !canvas.height) return false
      const pixels = context.getImageData(0, 0, canvas.width, canvas.height).data
      for (let p = 3; p < pixels.length; p += 4) if (pixels[p]) return true
      return false
    })""",
        timeout=10000,
    )
    canvas.evaluate("(element) => element.scrollIntoView({block: 'center'})")
    expect(canvas).to_be_in_viewport()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    view._screenshot(page, "document", "dark", (390, 844), status="Alias search within the selected document")
    search.get_by_role("button", name="返回概览").click()
    _select(page, "查找节点", "Far")
    expect(page.get_by_text("Far entry", exact=True).first).to_be_visible()


def test_search_published_graphs(graph_sources: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    env = graph_sources
    monkeypatch.setattr(apps, "SessionLocal", sessionmaker(env["engine"], expire_on_commit=False))
    client = ProductAPI(env["base"], env["jwt"], env["dataset"])
    report = Evidence(Path(env["record_path"]).parent / "wiki-graph-search", mode="full")
    report.metadata.update(dataset=env["dataset"], limits=["Controlled graph publications, live SQL and Milvus, no external model calls"])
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
                        _wiki(page, env, view)
                    else:
                        _document(page, env, view)
                    assert not errors, errors
        report.contact_sheets()
        report.completed = True
        report.save()
    finally:
        client.session.close()
