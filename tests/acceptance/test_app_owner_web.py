"""Check the app owner read model with real credentials, filters and compact labels."""

from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
import sqlalchemy as sa
from playwright.sync_api import Response, expect, sync_playwright
from sqlalchemy.orm import sessionmaker

from api import apps
from api.db import db_models
from api.db.db_models import Dialog, Memory, Search, User
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.dataset_management_http import management_api as management_api
from tests.support.product_acceptance import product_web_server


def test_owner_filter_and_compact_model_labels(management_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = management_api
    owner, outside, member = env["users"]
    engine = env["engine"]
    sessions = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(apps, "SessionLocal", sessions)
    monkeypatch.setattr(db_models, "SessionLocal", sessions)
    report = Evidence(Path(env["record_path"]).parent / "app-owner", mode="full")
    client = ProductAPI(env["base"], env["jwt"][2], env["datasets"][0])
    report.secrets.append(client.token)
    report.save()
    ids: list[str] = []
    errors: list[str] = []
    try:
        with engine.begin() as db:
            db.execute(sa.update(User).where(User.id == owner).values(nickname="Product research"))
            for tenant, name in [(owner, "Shared notes"), (member, "Private library"), (outside, "Outside scope")]:
                for model in (Dialog, Search):
                    key = uuid4().hex
                    ids.append(key)
                    fields = {"llm_id": ""} if model is Dialog else {"created_by": tenant}
                    db.execute(sa.insert(model).values(id=key, tenant_id=tenant, name=name, description="Quarterly planning and review", **fields))
            key = uuid4().hex
            ids.append(key)
            db.execute(sa.insert(Memory).values(id=key, tenant_id=member, name="Field notes", llm_id="writer@east@Example", embd_id="embed@east@Example"))
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            layouts: list[tuple[Literal["light", "dark"], tuple[int, int]]] = [("light", (1440, 900)), ("dark", (390, 844))]
            for theme, viewport in layouts:
                with view._context(browser, theme, viewport, errors) as context:
                    context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                    page = context.new_page()
                    view._observe(page, errors, [])
                    for path, endpoint in [("studio", "chats"), ("search", "searches"), ("memory", "memories")]:
                        view._navigate(page, "/" + path)
                        title = "Field notes" if path == "memory" else "Shared notes"
                        expect(page.get_by_text(title, exact=True).first).to_be_visible(timeout=30000)
                        expect(page.get_by_text("Outside scope", exact=True)).to_have_count(0)
                        if theme == "dark":
                            page.locator('button[aria-label="List view"]').click()
                            item = page.locator('[data-slot="resource-row"]').filter(has_text=title).locator('[data-slot="resource-caption"]')
                        else:
                            item = page.locator('[data-slot="resource-card"]').filter(has_text=title)
                        expect(item).to_be_visible()
                        if path == "memory":
                            expect(item).to_contain_text("writer")
                            expect(item).to_contain_text("embed")
                        else:
                            expect(item).to_contain_text("Product research")
                            label = item.locator('[title="Product research"] .truncate')
                            expect(label).to_be_visible()
                            assert label.evaluate("el => el.clientWidth >= el.scrollWidth"), path
                        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), path
                        view._screenshot(page, path, theme, viewport, status="Visible authorized owner or memory model pair")
                        if theme == "light" and path != "memory":

                            def scoped(response: Response, resource: str = endpoint) -> bool:
                                parsed = urlsplit(response.url)
                                return parsed.path.endswith("/" + resource) and parse_qs(parsed.query).get("owner_ids") == [owner]

                            page.locator('[data-filter-key="owner"]').click()
                            with page.expect_response(scoped) as response:
                                page.get_by_role("menuitemcheckbox", name="Product research").click()
                            page.keyboard.press("Escape")
                            payload = response.value.json()
                            assert payload["code"] == 0 and payload["data"]["total"] == 1
                            expect(page.get_by_text("Private library", exact=True)).to_have_count(0)
                            expect(page.get_by_text(title, exact=True).first).to_be_visible()
                    assert not errors, errors
        report.contact_sheets()
        report.finish()
    finally:
        client.session.close()
        with engine.begin() as db:
            for model in (Dialog, Search, Memory):
                db.execute(sa.delete(model).where(model.id.in_(ids)))
        with engine.connect() as reader:
            for model in (Dialog, Search, Memory):
                assert reader.scalar(sa.select(sa.func.count()).select_from(model).where(model.id.in_(ids))) == 0
