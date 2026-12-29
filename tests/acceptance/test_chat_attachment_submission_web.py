"""Exercise a failed first session and retry against the real file store, chat API and history."""

import io
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from PIL import Image
from playwright.sync_api import Page, Request, Route, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db.db_models import Knowledgebase
from common import settings
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.product_acceptance import product_web_server
from tests.support.rest_chat_contract import RestChatContract
from tests.support.rest_chat_contract import rest_chat_contract as rest_chat_contract
from tests.support.rest_chat_contract import runtime_upload_api as runtime_upload_api

VIEWPORT = (1440, 960)
FALLBACK = '<abc> & 二 < 三\n<b title="a > b">none</b>'


def _session_rejected(page: Page, chat: str, view: WebAcceptance, ctx: RestChatContract) -> None:
    posted: list[str] = []

    def record(request: Request) -> None:
        if request.method == "POST":
            posted.append(urlsplit(request.url).path)

    def refuse(route: Route) -> None:
        if route.request.method == "POST":
            route.fulfill(status=503, json={"code": 101, "message": "Unavailable"})
        else:
            route.fallback()

    path = f"/api/v1/chats/{chat}/sessions"
    page.on("request", record)
    page.route("**" + path, refuse)
    page.get_by_role("button", name="Upload file", exact=True).click()
    png = io.BytesIO()
    Image.new("RGB", (4, 3), "blue").save(png, format="PNG")
    with page.expect_response(lambda r: r.request.method == "POST" and urlsplit(r.url).path.endswith("/documents/upload")) as uploaded:
        page.locator('input[type="file"]').last.set_input_files({"name": "source.png", "mimeType": "image/png", "buffer": png.getvalue()})
    descriptor = uploaded.value.json()["data"]
    expect(page.get_by_text("1 attachments ready", exact=False)).to_be_visible()
    editor = page.locator("textarea:visible").last
    editor.press("Shift+Enter")
    editor.press("Enter")
    failure = page.locator('[data-run-notice="failed"]')
    expect(failure).to_be_visible(timeout=15000)
    assert posted.count(path) == 1 and not any(item.endswith(("/chat/completions", "/llm/chat_service_sse")) for item in posted)
    assert not ctx.provider["calls"] and not ctx.snapshot()["sessions"]
    view._screenshot(page, "app-retry", "light", VIEWPORT, status="Rejected session retains the attached image")
    page.unroute("**" + path, refuse)
    with page.expect_response(lambda r: r.request.method == "POST" and urlsplit(r.url).path.endswith("/chat/completions")) as completed:
        failure.get_by_role("button").first.click()
    answer = completed.value
    assert answer.ok
    body = answer.request.post_data_json
    assert body["chat_id"] == chat and body["messages"][-1]["files"][0]["id"] == descriptor["id"]
    expect(page.get_by_text("Controlled answer", exact=True).first).to_be_visible(timeout=15000)
    assert posted.count(path) == 2 and sum(item.endswith("/chat/completions") for item in posted) == 1
    assert sum(item.endswith("/documents/upload") for item in posted) == 1
    assert not any(item.endswith("/llm/chat_service_sse") for item in posted)
    assert len(ctx.provider["calls"]) == 1 and "data:image/png" in str(ctx.provider["calls"][0]["history"])
    saved = ctx.read_session(body["session_id"])
    assert saved and [m["files"] for m in saved["message"] if m["role"] == "user"] == [[descriptor]]
    view._screenshot(page, "image-sent", "light", VIEWPORT, status="One uploaded image and one committed answer")
    page.remove_listener("request", record)


def _literal_answer(page: Page, view: WebAcceptance, ctx: RestChatContract) -> None:
    editor = page.locator("textarea:visible").last
    editor.fill("Find an absent passage")
    with page.expect_response(lambda r: r.request.method == "POST" and urlsplit(r.url).path.endswith("/chat/completions")) as completed:
        editor.press("Enter")
    answer = completed.value
    assert answer.ok
    saved = ctx.read_session(answer.request.post_data_json["session_id"])
    assert saved
    stored = saved["message"][-1]["content"]
    assert stored.startswith("<retrieving>") and stored.count("</retrieving>") == 1
    assert stored.partition("</retrieving>")[2] == FALLBACK
    for state in ("sent", "reopened"):
        if state == "reopened":
            page.reload(wait_until="networkidle")
        visible = page.locator(".markdown-content").filter(has_text="<abc>").last
        expect(visible).to_be_visible(timeout=15000)
        expect(visible).to_contain_text('<b title="a > b">none</b>')
        expect(visible.locator("abc, b[title]")).to_have_count(0)
        view._screenshot(page, "literal-" + state, "light", VIEWPORT, status="Stored fallback rendered as answer text")
    assert len(ctx.provider["calls"]) == 1


def test_attachment_session_retry_and_literal_history(rest_chat_contract: RestChatContract, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = rest_chat_contract
    env = ctx.runtime
    dataset = ctx.datasets["parsed"]
    with Session(env["engine"]) as db:
        knowledge = db.get(Knowledgebase, dataset)
        assert knowledge
        knowledge.embd_id = ""
        db.commit()

    async def no_passages(question: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["kb_ids"] == [dataset]
        return {"total": 0, "chunks": [], "doc_aggs": []}

    monkeypatch.setattr(settings.retriever, "retrieval", no_passages)
    chat = ctx.create_chat(
        name="Evidence review",
        llm_id=ctx.model_id("chat"),
        dataset_ids=[dataset],
        prompt_config={"system": "Answer with {knowledge}", "parameters": [{"key": "knowledge"}], "empty_response": FALLBACK, "refine_multiturn": False},
    )
    report = Evidence(Path(env["record_path"]).parent / "chat-submission", mode="full")
    client = ProductAPI(env["base"], env["jwt"], dataset)
    report.secrets.append(client.token)
    errors: list[str] = []
    report.save()
    try:
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            with view._context(browser, "light", VIEWPORT, errors) as context:
                context.add_init_script("localStorage.setItem('i18n_language','en-US')")
                page = context.new_page()
                page.set_default_timeout(12500)
                view._observe(page, errors, [])
                try:
                    view._navigate(page, f"/explore/{chat['id']}")
                    _session_rejected(page, chat["id"], view, ctx)
                    view._navigate(page, f"/explore/{chat['id']}")
                    _literal_answer(page, view, ctx)
                except BaseException:
                    view._screenshot(page, "submission-failure", "light", VIEWPORT, status="Last state before failure")
                    raise
            assert not errors
        report.completed = True
    finally:
        client.session.close()
        report.contact_sheets()
        report.save()
