"""Resize real chat drafts without changing requests, attachments or execution identity."""

import io
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

import sqlalchemy as sa
from PIL import Image
from playwright.sync_api import Browser, Locator, Page, Request, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db.db_models import APIToken
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.agent_update_release import message_dsl, update
from tests.support.agent_update_release import release_api as release_api
from tests.support.product_acceptance import product_web_server
from tests.support.registered_model import register_model
from tests.support.rest_chat_contract import RestChatContract
from tests.support.rest_chat_contract import rest_chat_contract as rest_chat_contract
from tests.support.rest_chat_contract import runtime_upload_api as runtime_upload_api

DESKTOP = (1440, 960)
PHONE = (390, 844)
DRAFT = "What observations support this result?"
Theme = Literal["light", "dark"]


def _height(area: Locator) -> int:
    return int(area.evaluate("el => el.clientHeight"))


def _touch(page: Page, handle: Locator) -> None:
    box = handle.bounding_box()
    assert box
    cdp = page.context.new_cdp_session(page)
    try:
        cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": True})
        start = {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2}
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [start]})
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{**start, "y": start["y"] - 88}]})
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    finally:
        cdp.detach()


def _resize(page: Page, view: WebAcceptance, slug: str, size: tuple[int, int], theme: Theme, *, chinese: bool = False) -> Locator:
    area = page.locator(".chat-composer textarea.prompt-input-textarea:visible").last
    expect(area).to_be_enabled()
    handle = page.get_by_role("slider", name="调整输入框高度" if chinese else "Resize message input", exact=True)
    expect(handle).to_be_visible()
    area.fill(DRAFT)
    natural = _height(area)
    assert natural >= 40
    box = handle.bounding_box()
    assert box
    if size == PHONE:
        _touch(page, handle)
    else:
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x, y - 88, steps=6)
        page.mouse.up()
    expect(area).to_have_attribute("data-manual-height", "true")
    assert abs(_height(area) - natural - 88) <= 2
    expect(area).to_have_value(DRAFT)
    handle.press("End")
    limit = min(400, int(size[1] * 0.45))
    assert _height(area) == limit
    assert area.evaluate("el => el.closest('form').getBoundingClientRect().bottom <= innerHeight")
    handle.press("Home")
    assert _height(area) == 40
    area.fill("\n".join([DRAFT] * 24))
    assert _height(area) == 40
    assert area.evaluate("el => el.scrollHeight > el.clientHeight && getComputedStyle(el).overflowY === 'auto'")
    handle.press("ArrowUp")
    assert _height(area) == 56
    handle.press("ArrowDown")
    assert _height(area) == 40
    handle.press("Enter")
    expect(area).not_to_have_attribute("data-manual-height", "true")
    assert _height(area) > natural
    area.fill(DRAFT)
    assert _height(area) == natural
    handle.press("End")
    if size == PHONE:
        page.set_viewport_size({"width": size[0], "height": 440})
        expect(handle).to_have_attribute("max", "198")
        assert _height(area) == 198
        assert area.evaluate("el => el.closest('form').getBoundingClientRect().bottom <= innerHeight")
        page.set_viewport_size({"width": size[0], "height": size[1]})
    else:
        page.locator(".composer-resize-handle > span").dblclick()
        expect(area).not_to_have_attribute("data-manual-height", "true")
        assert _height(area) == natural
        handle.press("ArrowUp")
    expect(handle).to_be_focused()
    expect(area).to_have_value(DRAFT)
    assert page.evaluate("document.documentElement.scrollWidth<=window.innerWidth")
    view._screenshot(page, slug, theme, size, status="Keyboard focus, draft and send controls remain visible")
    return area


@contextmanager
def _page(view: WebAcceptance, browser: Browser, route: str, slug: str, size: tuple[int, int], theme: Theme, *, chinese: bool = False) -> Iterator[tuple[Page, list[Request]]]:
    errors: list[str] = []
    submitted: list[Request] = []
    with view._context(browser, theme, size, errors) as context:
        context.add_init_script(f"localStorage.setItem('i18n_language','{'zh-CN' if chinese else 'en-US'}')")
        page = context.new_page()
        page.emulate_media(reduced_motion="reduce")
        view._observe(page, errors, [])
        page.on("request", lambda req: submitted.append(req) if req.method == "POST" and urlsplit(req.url).path.endswith(("/completions", "/chat_service_sse")) else None)
        try:
            page.goto(view.web_base + route, wait_until="networkidle", timeout=45000)
            yield page, submitted
        except Exception:
            view._screenshot(page, slug + "-unexpected", theme, size, status="Resize interrupted")
            raise


def _upload(page: Page) -> dict[str, Any]:
    page.get_by_role("button", name="Upload file", exact=True).click()
    png = io.BytesIO()
    Image.new("RGB", (4, 3), "blue").save(png, format="PNG")
    with page.expect_response(lambda r: r.request.method == "POST" and urlsplit(r.url).path.endswith("/documents/upload")) as uploaded:
        page.locator('input[type="file"]').last.set_input_files({"name": "observation.png", "mimeType": "image/png", "buffer": png.getvalue()})
    expect(page.get_by_text("1 attachments ready", exact=False)).to_be_visible()
    return uploaded.value.json()["data"]


def test_resize_chat_and_comparison(rest_chat_contract: RestChatContract, tmp_path: Path) -> None:
    ctx = rest_chat_contract
    env = ctx.runtime
    with Session(env["engine"]) as db:
        register_model(db, tenant_id=env["owners"][0], provider_name=ctx.factory, model_name="chat", instance_name="Second", api_key="controlled")
        db.commit()
    chat = ctx.create_chat(name="Research review", llm_id=ctx.model_id("chat"))
    route = "/explore/" + chat["id"]
    client = ProductAPI(env["base"], env["jwt"], ctx.datasets["parsed"])
    report = Evidence(Path(os.environ.get("AGENT_RELEASE_EVIDENCE", tmp_path)) / "chat-resize", mode="full")
    report.secrets.append(client.token)
    report.save()
    try:
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            with _page(view, browser, "/home", "home", DESKTOP, "light") as (page, submitted):
                _resize(page, view, "home", DESKTOP, "light")
                assert not submitted
            with _page(view, browser, route, "comparison", DESKTOP, "dark") as (page, submitted):
                page.get_by_role("button", name="Compare models", exact=True).click()
                expect(page.get_by_text("One question, different perspectives", exact=True)).to_be_visible()
                _resize(page, view, "comparison", DESKTOP, "dark")
                assert not submitted
            with _page(view, browser, route, "explore", DESKTOP, "light") as (page, submitted):
                descriptor = _upload(page)
                field = _resize(page, view, "explore", DESKTOP, "light")
                expect(page.get_by_text("1 attachments ready", exact=False)).to_be_visible()
                assert not submitted
                field.press("Enter")
                answer = page.get_by_text("Controlled answer", exact=True).first
                expect(answer).to_be_visible(timeout=15000)
                assert len(submitted) == len(ctx.provider["calls"]) == 1
                payload = submitted[0].post_data_json
                assert payload["chat_id"] == chat["id"] and payload["messages"][-1]["files"][0]["id"] == descriptor["id"]
                saved = ctx.read_session(payload["session_id"])
                assert saved
                assert [(m["content"], m["files"]) for m in saved["message"] if m["role"] == "user"] == [(DRAFT, [descriptor])]
                page.get_by_role("slider", name="Resize message input").press("End")
                expect(answer).to_be_in_viewport()
                view._screenshot(page, "sent", "light", DESKTOP, status="One committed turn remains visible above the expanded input")
        report.completed = True
    finally:
        client.session.close()
        report.contact_sheets()
        report.save()


def test_resize_agent_and_public_share(release_api: dict[str, Any], tmp_path: Path) -> None:
    env = release_api
    dsl = message_dsl("Received one observation")
    dsl["components"]["begin"]["obj"]["params"] = {"mode": "conversational", "prologue": "Welcome"}
    response = env["client"].post(f"{env['base']}/api/v1/agents", json={"title": "Lab notes", "dsl": dsl}, timeout=15)
    assert response.status_code == 200 and response.json()["retcode"] == 0
    agent = response.json()["data"]["id"]
    update(env, agent, {"dsl": dsl, "release": True})
    beta = uuid4().hex
    with Session(env["engine"]) as db:
        db.scalars(sa.select(APIToken).where(APIToken.token == env["keys"][0])).one().beta = beta
        db.commit()
    report = Evidence(Path(os.environ.get("AGENT_RELEASE_EVIDENCE", tmp_path)) / "agent-resize", mode="full")
    report.secrets.extend([*env["jwts"], *env["keys"], beta])
    report.save()
    client = ProductAPI(env["base"], env["jwts"][0], agent)
    try:
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            for public in [False, True]:
                slug, route, size, theme = (
                    ("share", f"/agent/share?shared_id={agent}&auth={beta}&release=true&locale=zh-CN", PHONE, "dark") if public else ("agent", f"/agent/{agent}/explore", DESKTOP, "light")
                )
                with _page(view, browser, route, slug, size, theme, chinese=public) as (page, submitted):
                    field = _resize(page, view, slug, size, theme, chinese=public)
                    assert not submitted
                    field.press("Enter")
                    expect(page.get_by_text("Received one observation", exact=True).last).to_be_in_viewport(timeout=15000)
                    assert len(submitted) == 1
                    assert submitted[0].post_data_json["query"] == DRAFT
        report.completed = True
    finally:
        client.session.close()
        report.contact_sheets()
        report.save()
