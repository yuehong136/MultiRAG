"""Exercise the two extraction editors and verify their saved text in the owned database."""

import os
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import sqlalchemy as sa
from playwright.sync_api import Locator, Page, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db.db_models import Memory
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.agent_update_release import release_api as release_api
from tests.support.memory_authorization import memory_api as memory_api
from tests.support.product_acceptance import product_web_server

DESKTOP = (1440, 960)
PHONE = (390, 844)
Theme = Literal["light", "dark"]


def _rows(field: Locator) -> float:
    return float(
        field.evaluate("""el => {
        const css = getComputedStyle(el)
        return (el.clientHeight - parseFloat(css.paddingTop) - parseFloat(css.paddingBottom)) / parseFloat(css.lineHeight)
    }""")
    )


def _edit(page: Page, name: str, minimum: int, value: str, *, resize: bool) -> Locator:
    field = page.get_by_role("textbox", name=name, exact=True)
    expect(field).to_be_editable()
    field.focus()
    expect(field).to_be_focused()
    assert field.evaluate("el => getComputedStyle(el).resize") == "vertical"
    field.fill("")
    assert abs(_rows(field) - minimum) < 0.1
    page.keyboard.insert_text("\n".join(["Long prompt"] * 48))
    assert abs(_rows(field) - 2 * minimum) < 0.1
    assert field.evaluate("el => el.scrollHeight > el.clientHeight && getComputedStyle(el).overflowY === 'auto'")
    field.fill(value)
    assert abs(_rows(field) - minimum) < 0.1
    if resize:
        field.scroll_into_view_if_needed()
        box = field.bounding_box()
        assert box
        x, y = box["x"] + box["width"] - 5, box["y"] + box["height"] - 5
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x, y + 55, steps=6)
        page.mouse.up()
        assert minimum + 1 < _rows(field) <= minimum * 2
    expect(field).to_have_value(value)
    return field


def _verify(env: dict[str, Any], mid: str, values: dict[str, str]) -> None:
    url = f"{env['base']}/api/v1/memories/{mid}"
    saved = env["client"].get(f"{url}/config", timeout=15).json()
    assert saved["retcode"] == 0 and {key: saved["data"][key] for key in values} == values
    other = {"Authorization": f"Bearer {env['jwts'][2]}"}
    for reply in (
        env["client"].get(f"{url}/config", headers=other, timeout=15),
        env["client"].put(url, json={"system_prompt": "denied"}, headers=other, timeout=15),
    ):
        assert reply.json()["retcode"] != 0 and reply.json()["data"] is False
    with Session(env["engine"]) as db:
        row = db.execute(sa.select(Memory.system_prompt, Memory.user_prompt).where(Memory.id == mid, Memory.tenant_id == env["owners"][0])).mappings().one()
        assert dict(row) == values


def _change(view: WebAcceptance, page: Page, mid: str, size: tuple[int, int], theme: Theme) -> dict[str, str]:
    view._navigate(page, f"/memory/{mid}/settings")
    page.get_by_role("tab", name="Extraction").click()
    values = {"system_prompt": f"{theme} rules\n  {{source}}", "user_prompt": f"{theme} prompt\n  {{{{ input }}}}"}
    system = _edit(page, "System prompt", 8, values["system_prompt"], resize=size == DESKTOP)
    height = _rows(system)
    user = _edit(page, "User prompt", 6, values["user_prompt"], resize=size == DESKTOP)
    assert _rows(system) == height
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    view._screenshot(page, "prompts", theme, size, status="Independent extraction prompt editors")
    with page.expect_response(lambda r: r.request.method == "PUT" and urlsplit(r.url).path == f"/api/v1/memories/{mid}") as saved:
        page.get_by_role("button", name="Save", exact=True).click()
    assert saved.value.json()["retcode"] == 0
    sent = saved.value.request.post_data_json
    assert {key: sent[key] for key in values} == values
    assert not any("height" in key or "rows" in key for key in sent)
    page.reload()
    page.get_by_role("tab", name="Extraction").click()
    expect(system).to_have_value(values["system_prompt"])
    expect(user).to_have_value(values["user_prompt"])
    assert abs(_rows(system) - 8) < 0.1 and abs(_rows(user) - 6) < 0.1
    return values


def test_extraction_prompts_resize_and_save(memory_api: dict[str, Any], tmp_path: Path) -> None:
    env = memory_api
    mid = env["memories"]["private"]
    client = ProductAPI(env["base"], env["jwts"][0], env["owners"][0])
    report = Evidence(Path(os.environ.get("AGENT_RELEASE_EVIDENCE", tmp_path)) / "memory-prompts", mode="full")
    report.secrets.extend(env["jwts"])
    report.save()
    errors: list[str] = []
    cases: list[tuple[Theme, tuple[int, int]]] = [("light", DESKTOP), ("dark", PHONE)]
    try:
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            for theme, size in cases:
                with view._context(browser, theme, size, errors) as context:
                    context.add_init_script("localStorage.setItem('i18n_language','en-US')")
                    page = context.new_page()
                    view._observe(page, errors, [])
                    try:
                        values = _change(view, page, mid, size, theme)
                        _verify(env, mid, values)
                    except Exception:
                        view._screenshot(page, "interrupted", theme, size, status="Prompt verification interrupted")
                        raise
        assert not errors, errors
        report.completed = True
    finally:
        client.session.close()
        report.contact_sheets()
        report.save()
