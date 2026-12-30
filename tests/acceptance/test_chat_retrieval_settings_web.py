"""Exercise saved retrieval settings through both editors and the real chat API."""

import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Page, Response, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db.db_models import Dialog
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.product_acceptance import product_web_server
from tests.support.registered_model import register_model
from tests.support.rest_chat_contract import RestChatContract
from tests.support.rest_chat_contract import rest_chat_contract as rest_chat_contract
from tests.support.rest_chat_contract import runtime_upload_api as runtime_upload_api

VIEWPORT = (1440, 960)
RETIRED = {"toc_enhance", "use_kg"}


ZERO_SETTINGS = dict.fromkeys(("temperature", "top_p", "presence_penalty", "frequency_penalty"), 0)


def _save(page: Page, chat: str, reply: str, ctx: RestChatContract) -> None:
    def updated(response: Response) -> bool:
        return response.request.method == "PUT" and urlsplit(response.url).path == f"/api/v1/chats/{chat}"

    with page.expect_response(updated) as update:
        page.get_by_role("button", name="Save", exact=True).click()
    response = update.value
    body = response.request.post_data_json
    assert {"tenant_llm_id", "tenant_rerank_id"}.isdisjoint(body)
    assert body["llm_id"] == ctx.model_id("chat")
    assert body["rerank_id"] == ctx.model_id("rerank")
    assert ZERO_SETTINGS.items() <= body["llm_setting"].items()
    assert "max_tokens" not in body["llm_setting"]
    prompt = body["prompt_config"]
    assert not RETIRED.intersection(prompt)
    assert prompt["keyword"] and prompt["reasoning"] and prompt["empty_response"] == reply
    assert response.ok and response.json()["code"] == 0, response.json().get("message")


def _delete_topic(view: WebAcceptance, page: Page, chat: str, ctx: RestChatContract) -> None:
    sessions = f"/chats/{chat}/sessions"
    sibling, target = [ctx.request("POST", sessions, json={"name": name}).json()["data"]["id"] for name in ("Birds", "Tides")]
    removed: list[str] = []
    page.on("request", lambda req: removed.append(req.url) if req.method == "DELETE" else None)
    view._navigate(page, f"/explore/{chat}/{target}")
    page.get_by_role("tab", name="Topics", exact=True).click()
    page.get_by_role("button", name="Actions for Tides", exact=True).press("Enter")
    page.get_by_role("menuitem", name="Delete", exact=True).click()
    dialog = page.get_by_role("alertdialog")
    expect(dialog).to_contain_text("Delete “Tides”?")
    view._screenshot(page, "explore-delete", "light", VIEWPORT, status="Confirm the active topic")
    with page.expect_response(lambda event: event.request.method == "DELETE" and urlsplit(event.url).path == f"/api/v1{sessions}") as deleted:
        dialog.get_by_role("button", name="Delete", exact=True).press("Enter")
    response = deleted.value
    assert response.request.post_data_json == {"ids": [target]}
    assert response.ok and response.json()["code"] == 0
    expect(page.locator(f'[data-conversation="{target}"]')).to_have_count(0)
    expect(page.locator(f'[data-conversation="{sibling}"]')).to_be_focused()
    expect(page).to_have_url(f"{view.web_base}/explore/{chat}/{sibling}")
    assert ctx.read_session(target) is None
    remaining = ctx.read_session(sibling)
    assert remaining is not None and remaining["name"] == "Birds"
    assert removed == [response.url]


def _explore(view: WebAcceptance, page: Page, chat: str, ctx: RestChatContract) -> None:
    _delete_topic(view, page, chat, ctx)
    page.get_by_role("button", name="Chat settings", exact=True).click()
    page.get_by_text("Advanced settings", exact=True).click()
    expect(page.get_by_text("Keyword analysis", exact=True)).to_be_visible()
    for label in ("TOC enhancement", "Use knowledge graph"):
        expect(page.get_by_text(label, exact=True)).to_have_count(0)
    reply = page.get_by_placeholder("e.g. Sorry, I couldn't find anything relevant")
    expect(reply).to_have_value("Original reply")
    reply.fill("Explore reply")
    page.get_by_text("Keyword analysis", exact=True).scroll_into_view_if_needed()
    view._screenshot(page, "explore-retrieval", "light", VIEWPORT, status="Current retrieval controls")
    _save(page, chat, "Explore reply", ctx)


def _add_variable(view: WebAcceptance, page: Page) -> None:
    def open_form() -> None:
        page.get_by_role("button", name="Variables", exact=True).click()
        page.get_by_role("button", name="Add variable", exact=True).click()

    edits: list[str] = []
    page.on("request", lambda req: edits.append(req.method) if req.method in {"PUT", "PATCH"} else None)
    open_form()
    dialog = page.get_by_role("dialog", name="Add variable", exact=True)
    field = dialog.get_by_role("textbox", name="Variable name")
    for value, message in (("   ", "Enter a variable name"), (" knowledge ", "This variable already exists")):
        field.fill(value)
        field.press("Enter")
        expect(dialog.get_by_role("alert")).to_have_text(message)
        expect(field).to_be_focused()
    view._screenshot(page, "studio-duplicate", "light", VIEWPORT, status="Inline duplicate name")
    dialog.get_by_role("button", name="Cancel").click()
    expect(dialog).to_be_hidden()
    open_form()
    expect(field).to_have_value("")
    expect(dialog.get_by_role("alert")).to_have_count(0)
    field.fill("  department  ")
    dialog.get_by_role("switch", name="Optional").click()
    field.press("Enter")
    expect(dialog).to_be_hidden()
    open_form()
    expect(dialog.get_by_role("switch", name="Optional")).not_to_be_checked()
    field.fill("region")
    field.press("Enter")
    expect(dialog).to_be_hidden()
    assert not edits


def _studio(view: WebAcceptance, page: Page, chat: str, ctx: RestChatContract) -> None:
    url = f"{view.web_base}/studio/create-app?dialog_id={chat}"
    page.goto(url, wait_until="networkidle", timeout=45000)
    expect(page).to_have_url(url)
    expect(page.get_by_text("Product research 1", exact=True).first).to_be_visible()
    _add_variable(view, page)
    page.get_by_role("tab", name="Knowledge", exact=True).click()
    section = page.get_by_role("button", name="Knowledge enhancements")
    if section.get_attribute("aria-expanded") != "true":
        section.click()
    expect(page.get_by_text("Keyword analysis", exact=True)).to_be_visible()
    for label in ("Table of contents enhancement", "Use knowledge graph"):
        expect(page.get_by_text(label, exact=True)).to_have_count(0)
    view._screenshot(page, "studio-retrieval", "light", VIEWPORT, status="Current retrieval controls")
    page.get_by_role("tab", name="Conversation", exact=True).click()
    page.get_by_role("button", name="Additional settings").click()
    reply = page.get_by_label("Response when no knowledge is found", exact=True)
    expect(reply).to_have_value("Original reply")
    expect(page.get_by_text("Leave blank to use the default reply", exact=False)).to_be_visible()
    reply.fill("Studio reply")
    view._screenshot(page, "studio-empty-response", "light", VIEWPORT, status="Explains the default reply")
    _save(page, chat, "Studio reply", ctx)
    expect(page.get_by_text("Test chat does not support custom variable inputs yet.", exact=False)).to_be_visible()


def test_retrieval_editors_discard_retired_options(rest_chat_contract: RestChatContract) -> None:
    env = rest_chat_contract.runtime
    dataset = rest_chat_contract.datasets["parsed"]
    report = Evidence(Path(os.environ.get("MULTIRAG_D_EVIDENCE_DIR", Path(env["record_path"]).parent)) / "chat-retrieval", mode="full")
    client = ProductAPI(env["base"], env["jwt"], dataset)
    report.secrets.append(client.token)
    ids: list[str] = []
    errors: list[str] = []
    report.save()
    try:
        for index in range(2):
            chat = rest_chat_contract.create_chat(name=f"Product research {index}", llm_id=rest_chat_contract.model_id("chat"), rerank_id=rest_chat_contract.model_id("rerank"), dataset_ids=[dataset])
            ids.append(chat["id"])
        with Session(env["engine"]) as db:
            for chat in ids:
                record = db.get(Dialog, chat)
                assert record is not None
                record.llm_setting = {**ZERO_SETTINGS, "max_tokens": None}
                record.prompt_config = {
                    **record.prompt_config,
                    "system": "Answer with {knowledge}",
                    "parameters": [{"key": "knowledge", "optional": False}],
                    "keyword": True,
                    "reasoning": True,
                    "empty_response": "Original reply",
                    "toc_enhance": True,
                    "use_kg": False,
                }
            db.commit()
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            with view._context(browser, "light", VIEWPORT, errors) as context:
                context.add_init_script("localStorage.setItem('i18n_language','en-US')")
                page = context.new_page()
                view._observe(page, errors, [])
                for chat, editor, reply in zip(ids, (_explore, _studio), ("Explore reply", "Studio reply"), strict=True):
                    try:
                        editor(view, page, chat, rest_chat_contract)
                        with Session(env["engine"]) as db:
                            record = db.get(Dialog, chat)
                            assert record is not None and record.kb_ids == [dataset]
                            assert record.prompt_config["empty_response"] == reply
                            assert record.prompt_config["reasoning"] and record.prompt_config["keyword"]
                            assert not RETIRED.intersection(record.prompt_config)
                            assert record.llm_id == rest_chat_contract.model_id("chat")
                            assert record.rerank_id == rest_chat_contract.model_id("rerank")
                            assert ZERO_SETTINGS.items() <= record.llm_setting.items()
                            assert "max_tokens" not in record.llm_setting
                            if editor is _studio:
                                assert {item["key"]: item["optional"] for item in record.prompt_config["parameters"]} == {"knowledge": False, "department": True, "region": False}
                    except BaseException:
                        view._screenshot(page, "retrieval-failure", "light", VIEWPORT, status="Last state before failure")
                        raise
            with view._context(browser, "dark", VIEWPORT, errors) as context:
                context.add_init_script("localStorage.setItem('i18n_language','zh-CN')")
                page = context.new_page()
                view._observe(page, errors, [])
                page.goto(f"{base}/studio/create-app?dialog_id={ids[1]}", wait_until="networkidle", timeout=45000)
                expect(page.get_by_text("当前试聊不支持自定义变量输入", exact=False)).to_be_visible()
                page.get_by_role("button", name="变量", exact=True).click()
                page.get_by_role("button", name="添加变量", exact=True).click()
                field = page.get_by_role("textbox", name="变量名", exact=True)
                field.fill(" region ")
                field.press("Enter")
                expect(page.get_by_role("dialog").get_by_role("alert")).to_have_text("变量名已存在")
                view._screenshot(page, "studio-duplicate", "dark", VIEWPORT, status="Reload reads the saved required variable")
            assert not errors
        report.completed = True
    finally:
        client.session.close()
        report.contact_sheets()
        report.save()


def test_turn_thinking_survives_retry_but_never_changes_chat_settings(rest_chat_contract: RestChatContract) -> None:
    ctx = rest_chat_contract
    env = ctx.runtime
    with Session(env["engine"]) as db:
        register_model(db, tenant_id=env["owners"][0], provider_name=ctx.factory, model_name="chat", instance_name="Second", api_key="controlled")
        db.commit()
    chat = ctx.create_chat(name="Field notes", llm_id=ctx.model_id("chat"), prompt_config={"system": "Compare", "parameters": [], "refine_multiturn": False})
    saved = ctx.read_chat(chat["id"])
    report = Evidence(Path(os.environ.get("MULTIRAG_D_EVIDENCE_DIR", Path(env["record_path"]).parent)) / "chat-thinking", mode="full")
    client = ProductAPI(env["base"], env["jwt"], ctx.datasets["parsed"])
    report.secrets.append(client.token)
    report.save()
    errors: list[str] = []
    try:
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            for route, size, theme in (("explore", VIEWPORT, "light"), ("home", (390, 844), "dark")):
                with view._context(browser, theme, size, errors) as context:
                    context.add_init_script("localStorage.setItem('i18n_language','en-US')")
                    page = context.new_page()
                    page.emulate_media(reduced_motion="reduce")
                    page.set_default_timeout(12000)
                    view._observe(page, errors, [])
                    try:
                        path = f"/{route}/{chat['id']}"
                        if route == "home":
                            topic = ctx.request("POST", f"/chats/{chat['id']}/sessions", json={"name": "Observation"}).json()["data"]["id"]
                            view._navigate(page, f"{path}/{topic}")
                        else:
                            view._navigate(page, path)
                        picker = page.get_by_role("combobox", name="Thinking", exact=True)
                        draft = page.locator(".chat-composer textarea.prompt-input-textarea:visible").last
                        expect(picker).to_have_attribute("aria-description", "Use app setting")
                        draft.fill("Which observation?")
                        picker.press("Enter")
                        option = page.get_by_role("option", name="On", exact=True)
                        expect(option).to_be_visible()
                        assert page.evaluate("document.documentElement.scrollWidth<=window.innerWidth")
                        view._screenshot(page, f"{route}-picker", theme, size, status="Thinking choices for a single turn")
                        page.keyboard.press("Escape")
                        expect(picker).to_be_focused()
                        expect(draft).to_have_value("Which observation?")
                        picker.press("Enter")
                        option.press("Enter")
                        expect(picker).to_have_attribute("aria-description", "On")
                        with page.expect_response("**/chat/completions") as submitted:
                            draft.press("Enter")
                        turn = submitted.value.request.post_data_json
                        assert turn["thinking"] == "enabled" and turn["chat_id"] == chat["id"]
                        expect(page.get_by_text("Controlled answer", exact=True).first).to_be_visible(timeout=15000)
                        expect(picker).to_have_attribute("aria-description", "Use app setting")
                        assert ctx.provider["calls"][-1]["gen_conf"]["thinking"] == "enabled"
                        view._screenshot(page, f"{route}-answer", theme, size, status="The picker reset after sending")
                        if route == "explore":
                            retry = page.get_by_role("button", name=re.compile("^(Regenerate|Generate again)$")).last
                            with page.expect_response("**/chat/completions") as replay:
                                retry.press("Enter")
                            payload = replay.value.request.post_data_json
                            assert payload["thinking"] == "enabled" and payload["pass_all_history_messages"]
                            replay.value.finished()
                        view._navigate(page, f"{path}/{turn['session_id']}")
                        expect(picker).to_have_attribute("aria-description", "Use app setting")
                        draft.fill("Check again")
                        with page.expect_response("**/chat/completions") as reopened:
                            draft.press("Enter")
                        assert "thinking" not in reopened.value.request.post_data_json
                        reopened.value.finished()
                        assert ctx.provider["calls"][-1]["gen_conf"]["thinking"] == "disabled"
                        assert ctx.read_chat(chat["id"])["llm_setting"] == saved["llm_setting"]
                    except BaseException:
                        view._screenshot(page, f"{route}-failed", theme, size, status="Last state before failure")
                        raise
            with view._context(browser, "dark", VIEWPORT, errors) as context:
                context.add_init_script("localStorage.setItem('i18n_language','en-US')")
                page = context.new_page()
                page.emulate_media(reduced_motion="reduce")
                view._observe(page, errors, [])
                submitted = []
                page.on("request", lambda req: submitted.append(req.post_data_json) if req.method == "POST" and urlsplit(req.url).path == "/api/v1/chat/completions" else None)
                view._navigate(page, f"/explore/{chat['id']}")
                page.get_by_role("button", name="Compare models", exact=True).click()
                expect(page.get_by_text("One question, different perspectives", exact=True)).to_be_visible()
                try:
                    for i, value in enumerate(("System default", "Off")):
                        page.get_by_role("button", name=re.compile("^Adjust ")).nth(i).press("Enter")
                        picker = page.get_by_role("combobox", name="Thinking", exact=True)
                        picker.press("Enter")
                        page.get_by_role("option", name=value, exact=True).press("Enter")
                        expect(picker).to_have_attribute("aria-description", value)
                        if not i:
                            view._screenshot(page, "comparison", "dark", VIEWPORT, status="Separate model settings")
                        page.keyboard.press("Escape")
                        expect(picker).to_have_count(0)
                    draft = page.locator(".chat-composer textarea.prompt-input-textarea:visible").last
                    draft.fill("Compare observations")
                    draft.press("Enter")
                    expect(page.get_by_text("Controlled answer", exact=True)).to_have_count(2, timeout=15000)
                    assert sorted(turn["thinking"] for turn in submitted) == ["default", "disabled"]
                    assert all(not turn["store_history_messages"] and "session_id" not in turn for turn in submitted)
                    assert len({turn["llm_id"] for turn in submitted}) == 2
                    assert ctx.read_chat(chat["id"])["llm_setting"] == saved["llm_setting"]
                except BaseException:
                    view._screenshot(page, "comparison-failed", "dark", VIEWPORT, status="Last state before failure")
                    raise
            assert not errors
        report.completed = True
    finally:
        client.session.close()
        report.contact_sheets()
        report.save()
