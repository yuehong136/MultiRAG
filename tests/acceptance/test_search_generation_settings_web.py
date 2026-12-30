"""Check saved search model identity and effective generation controls in Chromium."""

import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import sqlalchemy as sa
from playwright.sync_api import Page, Response, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db.db_models import Search
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.product_acceptance import product_web_server
from tests.support.registered_model import register_model
from tests.support.rest_chat_contract import RestChatContract
from tests.support.rest_chat_contract import rest_chat_contract as rest_chat_contract
from tests.support.rest_chat_contract import runtime_upload_api as runtime_upload_api

DESKTOP = (1440, 960)
PHONE = (390, 844)


def _save(page: Page, ctx: RestChatContract, identifier: str, model: str, *, label: str = "Save settings") -> dict[str, Any]:
    def updated(response: Response) -> bool:
        return response.request.method == "PUT" and urlsplit(response.url).path == f"/api/v1/searches/{identifier}"

    save = page.get_by_role("button", name=label, exact=True)
    expect(save).to_be_enabled()
    with page.expect_response(updated) as changed:
        save.click()
    response = changed.value
    payload = response.request.post_data_json["search_config"]
    assert "llm_id" not in payload and payload["chat_id"] == model
    saved = payload["llm_setting"]
    assert set(saved) == {key + suffix for key in ("temperature", "top_p", "presence_penalty", "frequency_penalty") for suffix in ("", "_enabled")}
    assert response.status == 200 and response.json()["code"] == 0
    with Session(ctx.runtime["engine"]) as db:
        current = db.get(Search, identifier)
        assert current is not None and current.search_config["llm_setting"] == saved and current.search_config["chat_id"] == model
    expect(save).to_be_disabled()
    return saved


def _desktop(view: WebAcceptance, page: Page, ctx: RestChatContract, identifier: str, alternative: str) -> None:
    view._navigate(page, f"/search/{identifier}")
    page.get_by_role("button", name="Search settings", exact=True).click()
    dialog = page.get_by_role("dialog")
    temperature = dialog.get_by_role("switch", name="Temperature", exact=True)
    expect(temperature).to_be_checked()
    value = dialog.get_by_role("spinbutton", name="Temperature", exact=True)
    expect(value).to_have_value("0.00")
    selector = dialog.get_by_role("combobox", name="Chat model", exact=True)
    selector.click()
    page.get_by_role("option").filter(has_text="secondary").click()
    for name in ("Temperature", "Sampling threshold (Top P)", "Presence penalty", "Frequency penalty"):
        toggle = dialog.get_by_role("switch", name=name, exact=True)
        toggle.press("Space")
        expect(toggle).not_to_be_checked()
    expect(value).to_have_count(0)
    temperature.scroll_into_view_if_needed()
    view._screenshot(page, "disabled", "light", DESKTOP, status="Disabled controls preserve the last values for this model")
    saved = _save(page, ctx, identifier, alternative)
    assert saved["temperature"] == 0 and all(not flag for key, flag in saved.items() if key.endswith("_enabled"))
    ctx.provider["answer"] = "1. More details?"
    response = ctx.request("POST", "/chat/recommendation", json={"search_id": identifier, "question": "Details?"})
    assert response.json()["data"] == ["More details?"]
    effective = ctx.provider["calls"][-1]["gen_conf"]
    assert {"temperature": 0.1, "top_p": 0.3, "presence_penalty": 0.4, "frequency_penalty": 0.7}.items() <= effective.items()
    page.reload(wait_until="networkidle")
    page.get_by_role("button", name="Search settings", exact=True).click()
    expect(temperature).not_to_be_checked()
    expect(selector).to_contain_text("secondary")
    temperature.press("Space")
    expect(value).to_have_value("0.00")
    dialog.get_by_role("button", name="Use default model").click()
    saved = _save(page, ctx, identifier, "")
    assert saved["temperature_enabled"] and saved["temperature"] == 0
    response = ctx.request("POST", "/chat/recommendation", json={"search_id": identifier, "question": "Details?"})
    assert response.json()["data"] == ["More details?"]
    assert ctx.provider["calls"][-1]["gen_conf"]["temperature"] == 0


def test_search_generation_settings_round_trip(rest_chat_contract: RestChatContract) -> None:
    ctx = rest_chat_contract
    env = ctx.runtime
    client = ProductAPI(env["base"], env["jwt"], ctx.datasets["parsed"])
    report = Evidence(Path(os.environ.get("MULTIRAG_D_EVIDENCE_DIR", Path(env["record_path"]).parent)) / "search-generation", mode="full")
    report.secrets.append(client.token)
    report.save()
    errors: list[str] = []
    identifier = ""
    try:
        with Session(env["engine"]) as db:
            model = register_model(db, tenant_id=env["owners"][0], provider_name=ctx.factory, model_name="chat", instance_name="secondary", api_key="controlled")
            alternative = model.id
            db.commit()
        env["journal"].event("reserve-web-search", owner=env["owners"][0], model=alternative)
        created = ctx.request(
            "POST",
            "/searches",
            json={"name": "Research library", "search_config": {"summary": True, "kb_ids": [ctx.datasets["parsed"]], "chat_id": ctx.model_id("chat"), "llm_setting": {"temperature": 0}}},
        )
        assert created.status_code == 200 and created.json()["code"] == 0, created.text
        identifier = created.json()["data"]["search_id"]
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            for theme, locale, viewport in (("light", "en-US", DESKTOP), ("dark", "zh-CN", PHONE)):
                with view._context(browser, theme, viewport, errors) as context:
                    context.add_init_script(f"localStorage.setItem('i18n_language','{locale}')")
                    page = context.new_page()
                    view._observe(page, errors, [])
                    try:
                        if viewport == DESKTOP:
                            _desktop(view, page, ctx, identifier, alternative)
                        else:
                            view._navigate(page, f"/search/{identifier}")
                            page.get_by_role("button", name="搜索配置", exact=True).click()
                            expect(page.get_by_role("button", name="恢复默认模型")).to_have_count(0)
                            page.get_by_role("combobox", name="自由度", exact=True).click()
                            page.get_by_role("option", name="搜索默认值", exact=True).click()
                            expect(page.get_by_role("spinbutton", name="温度", exact=True)).to_have_value("0.10")
                            page.get_by_role("switch", name="存在惩罚", exact=True).scroll_into_view_if_needed()
                            assert page.evaluate("document.documentElement.scrollWidth<=window.innerWidth")
                            view._screenshot(page, "restored", "dark", PHONE, status="Saved defaults on the phone settings sheet")
                            saved = _save(page, ctx, identifier, "", label="保存配置")
                            assert saved["temperature"] == 0.1 and all(flag for key, flag in saved.items() if key.endswith("_enabled"))
                    except BaseException:
                        view._screenshot(page, "failure", theme, viewport, status="Last state before failure")
                        raise
        assert not errors
        report.completed = True
    finally:
        if identifier:
            with Session(env["engine"]) as db:
                db.execute(sa.delete(Search).where(Search.id == identifier))
                db.commit()
            with Session(env["engine"]) as db:
                assert db.get(Search, identifier) is None
        client.session.close()
        report.contact_sheets()
        report.save()
