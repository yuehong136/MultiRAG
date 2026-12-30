"""Real SSE delivery with a controlled pause after the first answer."""

import asyncio
import os
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import sqlalchemy as sa
import uvicorn  # noqa: F401 -- initialize before Canvas event-loop integration
from playwright.sync_api import Page, expect, sync_playwright
from sqlalchemy.orm import Session

from agent.canvas import Canvas
from api.db.db_models import APIToken
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.agent_update_release import message_dsl, update
from tests.support.agent_update_release import release_api as release_api
from tests.support.product_acceptance import product_web_server


def _create_agent(env: dict[str, Any]) -> tuple[str, str]:
    dsl = message_dsl("Partial answer")
    dsl["components"]["begin"]["obj"]["params"] = {"mode": "conversational", "prologue": "Welcome"}
    nodes = []
    for k, component in dsl["components"].items():
        obj = component["obj"]
        label = obj["component_name"]
        nodes.append({"id": k, "position": {"x": 40 + 380 * len(nodes), "y": 120}, "type": label.lower() + "Node", "data": {"name": label, "label": label, "form": obj["params"]}})
    dsl["graph"] = {"nodes": nodes, "edges": [{"id": "answer", "source": "begin", "sourceHandle": "start", "target": "Message:answer", "targetHandle": "end"}]}
    response = env["client"].post(f"{env['base']}/api/v1/agents", json={"title": "Live stream", "dsl": dsl}, timeout=30)
    assert response.status_code == 200 and response.json()["retcode"] == 0
    agent = response.json()["data"]["id"]
    update(env, agent, {"dsl": dsl, "release": True})
    beta = uuid4().hex
    with Session(env["engine"]) as db:
        token = db.scalars(sa.select(APIToken).where(APIToken.token == env["keys"][0])).one()
        token.beta = beta
        db.commit()
    return agent, beta


def _stop(page: Page, slug: str, answers: list[str]) -> None:
    before = len(answers)
    if slug == "editor":
        page.get_by_role("button", name="Run", exact=True).first.click()
        if page.get_by_role("button", name="Enter chat", exact=True).count():
            page.get_by_role("button", name="Enter chat", exact=True).click()
    field = page.locator("textarea:visible").last
    expect(field).to_be_enabled(timeout=12000)
    field.fill("Reading note")
    field.press("Enter")
    # Editor nodes also show the saved message. Confirm the live execution
    # crossed its output boundary before looking for transcript content.
    deadline = time.monotonic() + 12
    while len(answers) == before and time.monotonic() < deadline:
        page.wait_for_timeout(30)
    assert len(answers) == before + 1
    expect(page.get_by_text("Reading note", exact=True).last).to_be_visible()
    answer = page.get_by_text("Partial answer", exact=True).last
    expect(answer).to_be_visible(timeout=10000)
    stop = page.get_by_role("button", name="Stop", exact=True).last
    stop.press("Enter")
    expect(stop).to_have_count(0)
    expect(answer).to_be_visible()
    expect(field).to_be_enabled()
    expect(page.get_by_text("Cancellation requested", exact=False)).to_have_count(0)


def test_agent_stop_detaches_output(release_api: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = release_api
    agent, beta = _create_agent(env)
    report = Evidence(Path(os.environ.get("AGENT_RELEASE_EVIDENCE", tmp_path)) / "agent-stop", mode="full")
    report.secrets.extend([*env["jwts"], *env["keys"], beta])
    report.save()
    client = ProductAPI(env["base"], env["jwts"][0], agent)
    original = Canvas.run
    answers: list[str] = []
    posts: list[str] = []
    errors: list[str] = []

    async def pause(self: Canvas, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        async for item in original(self, **kwargs):
            yield item
            if item.get("event") == "message":
                answers.append(self.task_id)
                await asyncio.sleep(20)

    monkeypatch.setattr(Canvas, "run", pause)
    public = f"?shared_id={agent}&auth={beta}&release=true&locale=en-US"
    routes = {"explore": f"/agent/{agent}/explore", "editor": f"/agent/{agent}", "share": "/agent/share" + public, "widget": "/chats/widget" + public + "&mode=window&streaming=true"}
    try:
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            for slug, route in routes.items():
                size = (390, 844) if slug == "widget" else (1440, 960)
                with view._context(browser, "light", size, errors) as context:
                    context.add_init_script("localStorage.setItem('i18n_language','en-US')")
                    page = context.new_page()
                    view._observe(page, errors, [])
                    # The generic browser relay buffers replies. Let Chromium read
                    # the live chunked stream directly through the configured API.
                    page.route("**/completions*", lambda active: active.continue_())
                    page.on("request", lambda req: posts.append(urlsplit(req.url).path) if req.method == "POST" else None)
                    before = len(answers)
                    try:
                        page.goto(base + route, wait_until="networkidle", timeout=45000)
                        _stop(page, slug, answers)
                        assert len(answers) == before + 1 and answers[-1]
                        assert not any(path.endswith("/cancel") for path in posts)
                        view._screenshot(page, slug, "light", size, status="Stopped delivery retains the partial answer and re-enables input")
                    except Exception:
                        view._screenshot(page, slug + "-unexpected", "light", size, status="Unexpected stream behavior")
                        raise
        assert not errors, errors
        assert len([p for p in posts if p.endswith("/completions")]) == len(routes)
        assert not any(path.endswith("/cancel") for path in posts)
        report.completed = True
    finally:
        client.session.close()
        report.contact_sheets()
        report.save()
