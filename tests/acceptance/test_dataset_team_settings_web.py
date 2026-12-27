"""A member can save a shared dataset without resubmitting owner-only settings."""

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import sqlalchemy as sa
from playwright.sync_api import Response, expect, sync_playwright
from sqlalchemy.orm import sessionmaker

from api import apps
from api.db import db_models
from api.db.db_models import Knowledgebase, UserTenant
from scripts.acceptance.api import ProductAPI, response_data
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.dataset_management_http import management_api as management_api
from tests.support.product_acceptance import product_web_server


def test_shared_settings_save_and_revocation(management_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = management_api
    engine = env["engine"]
    owner, _, member = env["users"]
    dataset = env["datasets"][0]
    session = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(apps, "SessionLocal", session)
    monkeypatch.setattr(db_models, "SessionLocal", session)
    membership = sa.update(UserTenant).where(UserTenant.tenant_id == owner, UserTenant.user_id == member)
    with engine.begin() as db:
        assert db.execute(membership.values(role="normal")).rowcount == 1
        assert db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(permission="team")).rowcount == 1

    def readback() -> dict[str, Any]:
        with engine.connect() as reader:
            return dict(reader.execute(sa.select(Knowledgebase.__table__).where(Knowledgebase.id == dataset)).mappings().one())

    def is_save(reply: Response) -> bool:
        return reply.request.method == "PUT" and urlsplit(reply.url).path == f"/api/v1/datasets/{dataset}"

    report = Evidence(Path(env["record_path"]).parent / "dataset-team-settings", mode="full")
    client = ProductAPI(env["base"], env["jwt"][2], dataset)
    report.secrets.append(client.token)
    report.save()
    errors: list[str] = []
    try:
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            with view._context(browser, "light", (1320, 950), errors) as context:
                context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                page = context.new_page()
                view._observe(page, errors, [])
                view._navigate(page, f"/knowledge/{dataset}/settings")
                description = page.locator('textarea[name="description"]')
                save = page.locator('button[type="submit"][form="kb-settings-form"]')
                expect(description).to_be_visible(timeout=25000)
                expect(page.get_by_role("radio", name="Only me", exact=True)).to_have_count(0)
                expect(page.get_by_role("status", name="Access permission", exact=True)).to_have_text("Team visible")
                description.fill("Shared field notes")
                with page.expect_response(is_save) as saved:
                    save.click()
                reply = saved.value
                body = reply.request.post_data_json
                assert body["description"] == "Shared field notes"
                assert "permission" not in body and "permission" not in body.get("ext", {})
                response_data(reply.json(), label="Member settings save", http_status=reply.status)
                current = readback()
                assert current["description"] == "Shared field notes" and current["permission"] == "team"
                assert current["tenant_id"] == current["created_by"] == owner
                page.reload(wait_until="networkidle")
                expect(description).to_have_value("Shared field notes")
                view._screenshot(page, "member-saved", "light", (1320, 950), status="Team settings saved and reloaded")
                assert not errors, errors
                with engine.begin() as db:
                    assert db.execute(membership.values(status="0")).rowcount == 1
                description.fill("Revoked request")
                with page.expect_response(is_save) as rejected:
                    save.click()
                assert rejected.value.status == 200 and rejected.value.json()["code"] == 102
                assert readback() == current
                expect(description).to_have_value("Revoked request")
                assert errors == [f"Business error [102]: /api/v1/datasets/{dataset}"], errors
                errors.pop()
            owner_client = ProductAPI(env["base"], env["jwt"][0], dataset)
            report.secrets.append(owner_client.token)
            try:
                view = WebAcceptance(owner_client, report, base, lambda: None)
                with view._context(browser, "dark", (390, 844), errors) as context:
                    context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                    page = context.new_page()
                    view._observe(page, errors, [])
                    view._navigate(page, f"/knowledge/{dataset}/settings")
                    private = page.get_by_role("radio", name="Only me", exact=True)
                    expect(private).to_be_enabled(timeout=25000)
                    private.click()
                    with page.expect_response(is_save) as changed:
                        page.locator('button[type="submit"][form="kb-settings-form"]').click()
                    assert changed.value.request.post_data_json["permission"] == "me"
                    assert changed.value.json()["code"] == 0 and readback()["permission"] == "me"
                    page.reload(wait_until="networkidle")
                    expect(private).to_be_checked()
                    private.scroll_into_view_if_needed()
                    view._screenshot(page, "owner-private", "dark", (390, 844), status="Owner restricted access and reloaded")
                    assert not errors, errors
            finally:
                owner_client.session.close()
        report.contact_sheets()
        report.finish()
    finally:
        client.session.close()
