"""Edit both RAPTOR grouping controls in the real Web app, inspect SQL and reload."""

import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import sqlalchemy as sa
from playwright.sync_api import Response, expect, sync_playwright
from sqlalchemy.orm import sessionmaker

from api import apps
from api.db import db_models
from api.db.db_models import Document, Knowledgebase
from scripts.acceptance.api import ProductAPI, response_data
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.dataset_management_http import management_api as management_api
from tests.support.product_acceptance import product_web_server


def test_raptor_clustering_round_trip(management_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = management_api
    engine = env["engine"]
    dataset = env["datasets"][0]
    doc = env["documents"][0]
    session = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(apps, "SessionLocal", session)
    monkeypatch.setattr(db_models, "SessionLocal", session)

    def is_save(reply: Response) -> bool:
        return reply.request.method == "PUT" and urlsplit(reply.url).path == f"/api/v1/datasets/{dataset}"

    report = Evidence(Path(os.environ.get("AGENT_RELEASE_EVIDENCE", str(Path(env["record_path"]).parent))) / "raptor-settings", mode="full")
    client = ProductAPI(env["base"], env["jwt"][0], dataset)
    report.secrets.append(client.token)
    report.save()
    errors: list[str] = []
    try:
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            for theme, locale, size, cut_label, limit_label, token_label, before, after in [
                ("light", "en-US", (1440, 1000), "Split percentile", "Group ratio limit", "Maximum summary tokens", ("0.3", "0.5", "512"), ("0", "1", "1024")),
                ("dark", "zh-CN", (390, 844), "切分分位数", "分组比例上限", "摘要长度上限", ("0", "1", "1024"), ("1", "0", "2048")),
            ]:
                with view._context(browser, theme, size, errors) as context:
                    context.add_init_script(f"localStorage.setItem('i18n_language', '{locale}');")
                    context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                    page = context.new_page()
                    view._observe(page, errors, [])
                    view._navigate(page, f"/knowledge/{dataset}/settings")
                    disclosure = page.locator("[data-advanced-options]").last.locator("button[aria-expanded]").first
                    expect(disclosure).to_be_visible(timeout=25000)
                    if disclosure.get_attribute("aria-expanded") != "true":
                        disclosure.press("Enter")
                    inputs = [page.get_by_role("spinbutton", name=label, exact=True) for label in (cut_label, limit_label, token_label)]
                    for control, initial, value in zip(inputs, before, after, strict=True):
                        expect(control).to_have_value(initial)
                        control.fill(value)
                        control.press("Tab")
                        expect(control).to_have_value(value)
                    inputs[0].evaluate("node => node.scrollIntoView({block:'center'})")
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    view._screenshot(page, "raptor-grouping", theme, size, status="Grouping percentile and per-level limit")
                    with page.expect_response(is_save) as saved:
                        page.locator('button[type="submit"][form="kb-settings-form"]').click()
                    body = saved.value.request.post_data_json
                    raptor = body["parser_config"]["raptor"]
                    assert not {"tree_order", "threshold", "clustering_method", "tree_builder", "max_cluster", "random_seed", "ext"}.intersection(raptor)
                    expected = {"clustering_threshold": float(after[0]), "clustering_ratio": float(after[1]), "max_token": int(after[2]), "use_raptor": True}
                    assert expected.items() <= raptor.items()
                    assert "embedding_model" not in body
                    response_data(saved.value.json(), label="RAPTOR save", http_status=saved.value.status)
                    current = client.request("GET", client.path)["parser_config"]["raptor"]
                    assert expected.items() <= current.items()
                    with engine.connect() as reader:
                        assert reader.scalar(sa.select(Knowledgebase.parser_config).where(Knowledgebase.id == dataset))["raptor"] == current
                        assert reader.scalar(sa.select(Document.parser_config).where(Document.id == doc))["raptor"] == {"use_raptor": True}
                    page.reload(wait_until="networkidle")
                    expect(disclosure).to_be_visible(timeout=25000)
                    if disclosure.get_attribute("aria-expanded") != "true":
                        disclosure.press("Enter")
                    for control, value in zip(inputs, after, strict=True):
                        expect(control).to_have_value(value)
                    if locale == "en-US":
                        toggle = page.get_by_role("switch", name="Improve retrieval with RAPTOR")
                        submit = page.locator('button[type="submit"][form="kb-settings-form"]')
                        expect(toggle).to_have_attribute("aria-checked", "true")
                        toggle.press("Space")
                        expect(inputs[0]).to_be_hidden()
                        page.get_by_role("button", name="Discard", exact=True).click()
                        dialog = page.get_by_role("alertdialog")
                        dialog.get_by_role("button", name="Discard", exact=True).click()
                        expect(dialog).to_be_hidden()
                        expect(toggle).to_have_attribute("aria-checked", "true")
                        if disclosure.get_attribute("aria-expanded") != "true":
                            disclosure.press("Enter")
                        expect(inputs[0]).to_have_value("0")
                        requests: list[Response] = []
                        page.on("response", lambda response: requests.append(response) if is_save(response) else None)
                        # Invalidate the resource after editing. A rejected save must not retry
                        # with the retired payload or hide the page's unsaved controls.
                        toggle.press("Space")
                        target = sa.update(Knowledgebase).where(Knowledgebase.id == dataset)
                        with engine.begin() as db:
                            assert db.execute(target.values(status="0")).rowcount == 1
                        try:
                            with page.expect_response(is_save) as rejected:
                                submit.click()
                            error = rejected.value
                            assert error.status == 200 and error.json()["code"] == 102
                            sent = error.request.post_data_json["parser_config"]["raptor"]
                            assert sent["use_raptor"] is False
                            assert sent["clustering_threshold"] == 0 and sent["clustering_ratio"] == 1
                            expect(submit).to_be_enabled()
                            expect(toggle).to_have_attribute("aria-checked", "false")
                        finally:
                            with engine.begin() as db:
                                assert db.execute(target.values(status="1")).rowcount == 1
                        assert client.request("GET", client.path)["parser_config"]["raptor"] == current
                        assert len(requests) == 1
                        assert errors == [f"Business error [102]: /api/v1/datasets/{dataset}"], errors
                        errors.pop()
                    assert not errors, errors
        report.contact_sheets()
        report.completed = True
        report.save()
    finally:
        client.session.close()
