"""Exercise saved retrieval settings through both editors and the real chat API."""

from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Page, Response, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db.db_models import Dialog
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.product_acceptance import product_web_server
from tests.support.rest_chat_contract import RestChatContract
from tests.support.rest_chat_contract import rest_chat_contract as rest_chat_contract
from tests.support.rest_chat_contract import runtime_upload_api as runtime_upload_api

VIEWPORT = (1440, 960)
RETIRED = {"toc_enhance", "use_kg"}


def _save(page: Page, chat: str, reply: str) -> None:
    def updated(response: Response) -> bool:
        return response.request.method == "PUT" and urlsplit(response.url).path == f"/api/v1/chats/{chat}"

    with page.expect_response(updated) as update:
        page.get_by_role("button", name="Save", exact=True).click()
    response = update.value
    prompt = response.request.post_data_json["prompt_config"]
    assert not RETIRED.intersection(prompt)
    assert prompt["keyword"] and prompt["reasoning"] and prompt["empty_response"] == reply
    assert response.ok and response.json()["code"] == 0, response.json().get("message")


def _explore(view: WebAcceptance, page: Page, chat: str) -> None:
    view._navigate(page, f"/explore/{chat}")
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
    _save(page, chat, "Explore reply")


def _studio(view: WebAcceptance, page: Page, chat: str) -> None:
    url = f"{view.web_base}/studio/create-app?dialog_id={chat}"
    page.goto(url, wait_until="networkidle", timeout=45000)
    expect(page).to_have_url(url)
    expect(page.get_by_text("Product research 1", exact=True).first).to_be_visible()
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
    _save(page, chat, "Studio reply")


def test_retrieval_editors_discard_retired_options(rest_chat_contract: RestChatContract) -> None:
    env = rest_chat_contract.runtime
    dataset = rest_chat_contract.datasets["parsed"]
    report = Evidence(Path(env["record_path"]).parent / "chat-retrieval", mode="full")
    client = ProductAPI(env["base"], env["jwt"], dataset)
    report.secrets.append(client.token)
    ids: list[str] = []
    errors: list[str] = []
    report.save()
    try:
        for index in range(2):
            chat = rest_chat_contract.create_chat(name=f"Product research {index}", llm_id=rest_chat_contract.model_id("chat"), dataset_ids=[dataset])
            ids.append(chat["id"])
        with Session(env["engine"]) as db:
            for chat in ids:
                record = db.get(Dialog, chat)
                assert record is not None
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
                        editor(view, page, chat)
                        with Session(env["engine"]) as db:
                            record = db.get(Dialog, chat)
                            assert record is not None and record.kb_ids == [dataset]
                            assert record.prompt_config["empty_response"] == reply
                            assert record.prompt_config["reasoning"] and record.prompt_config["keyword"]
                            assert not RETIRED.intersection(record.prompt_config)
                    except BaseException:
                        view._screenshot(page, "retrieval-failure", "light", VIEWPORT, status="Last state before failure")
                        raise
            assert not errors
        report.completed = True
    finally:
        client.session.close()
        report.contact_sheets()
        report.save()
