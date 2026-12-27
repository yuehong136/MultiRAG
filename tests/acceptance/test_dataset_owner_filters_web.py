"""The knowledge list uses server counts and exact, bounded owner windows."""

from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Response, expect, sync_playwright
from sqlalchemy.orm import sessionmaker

from api import apps
from api.db import db_models
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.dataset_management_http import management_api as management_api
from tests.support.dataset_owner_filters import owner_catalog as owner_catalog
from tests.support.product_acceptance import product_web_server


def test_dataset_owner_counts_and_server_pages(owner_catalog: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = owner_catalog
    actor, shared, _ = env["users"]
    session = sessionmaker(env["engine"], expire_on_commit=False)
    monkeypatch.setattr(apps, "SessionLocal", session)
    monkeypatch.setattr(db_models, "SessionLocal", session)
    report = Evidence(Path(env["record_path"]).parent / "dataset-owners", mode="full")
    client = ProductAPI(env["base"], env["jwt"][0], env["datasets"][0])
    report.secrets.append(client.token)
    report.save()
    errors: list[str] = []

    def dataset_response(response: Response) -> bool:
        return response.request.method == "GET" and urlsplit(response.url).path == "/api/v1/datasets"

    def matches_page(response: Response, number: int, keywords: str | None = None) -> bool:
        query = parse_qs(urlsplit(response.url).query)
        return dataset_response(response) and query.get("page") == [str(number)] and query.get("owner_ids") == [shared] and query.get("keywords", [None]) == [keywords]

    try:
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            cases: list[tuple[Literal["light", "dark"], tuple[int, int]]] = [("light", (1320, 950)), ("dark", (390, 844))]
            for theme, viewport in cases:
                with view._context(browser, theme, viewport, errors) as context:
                    context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                    page = context.new_page()
                    view._observe(page, errors, [])
                    requests: list[Response] = []
                    page.on("response", lambda response: requests.append(response) if dataset_response(response) else None)
                    view._navigate(page, "/knowledge")
                    owner_button = page.get_by_role("button", name="Owner", exact=True)
                    expect(owner_button).to_be_visible(timeout=25000)
                    owner_button.click()
                    me = page.get_by_role("menuitemcheckbox").filter(has_text="Me")
                    team = page.get_by_role("menuitemcheckbox").filter(has_text="Research")
                    expect(me).to_contain_text("205")
                    expect(team).to_contain_text("25")
                    expect(page.get_by_role("menuitemcheckbox")).to_have_count(2)
                    view._screenshot(page, "owner-menu", theme, viewport, status="All visible owners and their counts")
                    with page.expect_response(lambda response: matches_page(response, 1)) as selected:
                        team.click()
                    data = selected.value.json()
                    assert data["total_datasets"] == 25 and len(data["data"]) == 12
                    assert all(row["tenant_id"] == shared for row in data["data"])
                    page.keyboard.press("Escape")
                    expect(page.get_by_text("Member notes", exact=True).first).to_be_visible()
                    with page.expect_response(lambda response: matches_page(response, 2)) as changed:
                        page.get_by_role("button", name="Next", exact=True).click()
                    second = changed.value.json()
                    assert second["total_datasets"] == 25 and len(second["data"]) == 12
                    assert not {row["id"] for row in second["data"]}.intersection(row["id"] for row in data["data"])
                    search = page.locator('input[type="search"]').first
                    with page.expect_response(lambda response: matches_page(response, 1, "Member notes")) as searched:
                        search.fill("Member notes")
                    assert searched.value.json()["total_datasets"] == 1
                    expect(page.get_by_text("Member notes", exact=True).first).to_be_visible()
                    assert page.evaluate("document.documentElement.scrollWidth<=window.innerWidth")
                    view._screenshot(page, "owner-result", theme, viewport, status="A bounded owner window and keyword search")
                    page.get_by_role("button").filter(has_text="Research").first.click()
                    with page.expect_response(lambda response: dataset_response(response) and set(parse_qs(urlsplit(response.url).query).get("owner_ids", [])) == {shared, actor}) as added:
                        me.click()
                    assert added.value.json()["total_datasets"] == 1
                    page.keyboard.press("Escape")
                    page.get_by_role("button", name="Clear filters", exact=True).click()
                    with page.expect_response(lambda response: dataset_response(response) and parse_qs(urlsplit(response.url).query).get("type") == ["filter"]) as reloaded:
                        page.reload(wait_until="networkidle")
                    assert reloaded.value.json()["data"]["total"] == 230
                    expect(owner_button).to_be_visible()
                    filtered = [parse_qs(urlsplit(response.url).query) for response in requests if "owner_ids=" in response.url]
                    assert filtered and all(query["page_size"] == ["12"] for query in filtered)
                    assert [query["page"] for query in filtered] == [["1"], ["2"], ["1"], ["1"]]
                    assert not errors, errors
        report.contact_sheets()
        report.finish()
    finally:
        client.session.close()
