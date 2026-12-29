"""Read and reimport a real version download, independent of list, draft and comparison."""

import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import sqlalchemy as sa
from playwright.sync_api import Locator, Page, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db.db_models import UserCanvas, UserCanvasVersion
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.agent_tags import tags_http_api
from tests.support.database import scratch_database
from tests.support.product_acceptance import product_web_server
from tests.support.resource_journal import ResourceJournal

DESKTOP = (1440, 960)
PHONE = (390, 844)
LABEL = "Reading notes"
IMPORTED = "Reopened archive"


def _dsl(text: str) -> dict[str, Any]:
    start = {"mode": "conversational"}
    answer = {"content": [text], "api_key": "fixture-private-key"}

    def node(identity: str, label: str, x: int, params: dict[str, Any]) -> dict[str, Any]:
        return {"id": identity, "position": {"x": x, "y": 120}, "type": label.lower() + "Node", "data": {"name": label, "label": label, "form": params}}

    return {
        "graph": {
            "nodes": [node("begin", "Begin", 40, start), node("reply", "Message", 420, answer)],
            "edges": [{"id": "deliver", "source": "begin", "sourceHandle": "start", "target": "reply", "targetHandle": "end"}],
        },
        "components": {
            "begin": {"obj": {"component_name": "Begin", "params": start}, "upstream": [], "downstream": ["reply"]},
            "reply": {"obj": {"component_name": "Message", "params": answer}, "upstream": ["begin"], "downstream": []},
        },
        "variables": {"interest": {"name": "Interest", "type": "string", "required": True, "value": "fixture-private-value"}},
        "globals": {"sys.query": "fixture-private-query", "interest": "fixture-private-default"},
        "history": ["fixture-private-run"],
        "messages": [],
        "reference": [],
        "retrieval": [],
    }


def _file(page: Page, button: Locator, text: str) -> dict[str, Any]:
    with page.expect_download(timeout=10000) as saved:
        button.press("Enter")
    download = saved.value
    try:
        assert download.suggested_filename.endswith(".json")
        raw = download.path().read_text()
        assert "fixture-private" not in raw
        data = json.loads(raw)
        assert "dsl" not in data and "schemaVersion" not in data and "nodes" not in data
        assert data["globals"] == {} and data["history"] == []
        assert data["variables"] == {"interest": {"name": "Interest", "type": "string", "required": True}}
        assert data["components"]["reply"]["obj"]["params"]["content"] == [text]
        assert data["components"]["begin"]["downstream"] == ["reply"]
        assert data["graph"]["nodes"][1]["data"]["form"]["content"] == [text]
        return data
    finally:
        download.delete()


def _history(page: Page, view: WebAcceptance, size: tuple[int, int]) -> dict[str, Any]:
    page.get_by_role("button", name="More actions", exact=True).press("Enter")
    page.get_by_role("menuitem", name="Version history", exact=True).click()
    if size == PHONE:
        page.get_by_role("button", name="Choose a version").click()
    page.locator(".agent-version-list button[aria-pressed]").filter(has_text="Archive").click()
    compare = page.get_by_role("combobox", name="Compare to")
    if size == DESKTOP:
        compare.click()
        page.get_by_role("option").filter(has_text="Comparison").click()
    download = page.get_by_role("button", name="Export JSON", exact=True)
    expect(download).to_be_enabled()
    result = _file(page, download, "Archived message")
    assert page.evaluate("document.documentElement.scrollWidth<=window.innerWidth")
    view._screenshot(page, "selected", "light", size, status="Downloaded the selected version during comparison")
    return result


def _draft(page: Page, saved: dict[str, Any]) -> None:
    block = page.locator('.react-flow__node[data-id="reply"]')
    expect(block).to_be_visible()
    box = block.bounding_box()
    assert box
    x = box["x"] + box["width"] / 2
    y = box["y"] + min(18, box["height"] / 2)
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 34, y + 48, steps=9)
    page.mouse.up()
    page.get_by_role("button", name="More actions", exact=True).press("Enter")
    draft = _file(page, page.get_by_role("menuitem", name="Export JSON", exact=True), "Stored message")
    assert saved["graph"]["nodes"][1]["position"] != draft["graph"]["nodes"][1]["position"]
    assert draft["components"] == saved["components"]


def _import(page: Page, view: WebAcceptance, content: dict[str, Any]) -> None:
    view._navigate(page, "/agents")
    page.get_by_role("button", name="Import", exact=True).click()
    dialog = page.get_by_role("dialog")
    upload = dialog.locator('input[type="file"]')
    upload.set_input_files({"name": "Archive.json", "mimeType": "application/json", "buffer": json.dumps(content).encode()})
    name = dialog.locator("#import-agent-name")
    expect(name).to_have_value("Archive")
    name.fill(IMPORTED)
    with page.expect_response(lambda response: response.request.method == "POST" and urlsplit(response.url).path == "/api/v1/agents") as created:
        dialog.get_by_role("button", name="Import and open").click()
    assert created.value.ok
    page.wait_for_url(re.compile(r"/agent/[a-f0-9]{32}"))
    expect(page.locator('.react-flow__node[data-id="reply"]')).to_be_visible()
    expect(page.get_by_text("Archived message", exact=True)).to_be_visible()
    view._screenshot(page, "reopened", "light", DESKTOP, status="A new editable agent made from the saved version")


def test_export_and_reimport_selected_version(tmp_path: Path) -> None:
    evidence = Path(os.environ.get("AGENT_RELEASE_EVIDENCE", tmp_path)) / "version-export"
    with scratch_database(tmp_path) as engine, tags_http_api(engine, evidence) as env:
        _roundtrip(env, evidence)


def _roundtrip(env: dict[str, Any], evidence: Path) -> None:
    owner = env["owners"][0]
    canvas, archived, other = (uuid4().hex for _ in range(3))
    report = Evidence(evidence, mode="full")
    client = ProductAPI(env["base"], env["jwts"][0], canvas)
    report.secrets.extend(env["jwts"])
    report.save()
    errors: list[str] = []
    ResourceJournal("Agent export").event("reserve-export", owner=owner, canvas=canvas, versions=[archived, other], titles=[LABEL, IMPORTED])
    owned = sa.and_(UserCanvas.user_id == owner, UserCanvas.title.in_([LABEL, IMPORTED]))
    try:
        with Session(env["engine"]) as db:
            db.add(UserCanvas(id=canvas, user_id=owner, title=LABEL, canvas_category="agent_canvas", permission="me", dsl=_dsl("Stored message")))
            db.add(UserCanvasVersion(id=archived, user_canvas_id=canvas, title="Archive", dsl=_dsl("Archived message")))
            db.add(UserCanvasVersion(id=other, user_canvas_id=canvas, title="Comparison", dsl=_dsl("Comparison message")))
            db.commit()
        denied = env["client"].get(f"{env['base']}/api/v1/agents/{canvas}/versions/{archived}", headers={"Authorization": f"Bearer {env['jwts'][1]}"}, timeout=10)
        assert denied.status_code == 200 and denied.json()["retcode"] == 103
        assert "fixture-private" not in denied.text and "Archived message" not in denied.text
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            creations: list[str] = []
            for size in (DESKTOP, PHONE):
                with view._context(browser, "light", size, errors) as context:
                    context.add_init_script("localStorage.setItem('i18n_language','en-US')")
                    page = context.new_page()
                    view._observe(page, errors, [])
                    page.on("request", lambda req: creations.append(urlsplit(req.url).path) if req.method in {"POST", "PUT"} and urlsplit(req.url).path.startswith("/api/v1/agents") else None)
                    try:
                        if size == DESKTOP:
                            view._navigate(page, "/agents")
                            page.get_by_role("button", name=f"Actions for {LABEL}", exact=True).press("ArrowDown")
                            stored = _file(page, page.get_by_role("menuitem", name="Export file", exact=True), "Stored message")
                        view._navigate(page, f"/agent/{canvas}")
                        if size == DESKTOP:
                            _draft(page, stored)
                            selected = _history(page, view, size)
                            assert not creations
                        else:
                            assert _history(page, view, size) == selected
                    except BaseException:
                        view._screenshot(page, "failure", "light", size, status="Last state before failure")
                        raise
            with view._context(browser, "light", DESKTOP, errors) as context:
                context.add_init_script("localStorage.setItem('i18n_language','en-US')")
                page = context.new_page()
                view._observe(page, errors, [])
                try:
                    _import(page, view, selected)
                except BaseException:
                    view._screenshot(page, "import-failure", "light", DESKTOP, status="Last state before failure")
                    raise
        assert not errors, errors
        with Session(env["engine"]) as db:
            assert db.get(UserCanvas, canvas).dsl == _dsl("Stored message")
            assert db.get(UserCanvasVersion, archived).dsl == _dsl("Archived message")
            assert db.get(UserCanvasVersion, other).dsl == _dsl("Comparison message")
            copy = db.scalars(sa.select(UserCanvas).where(UserCanvas.user_id == owner, UserCanvas.title == IMPORTED)).one()
            assert copy.id != canvas and copy.permission == "me" and not copy.release
            assert "fixture-private" not in json.dumps(copy.dsl)
            assert copy.dsl["components"]["reply"]["obj"]["params"]["content"] == ["Archived message"]
            assert copy.dsl["graph"]["edges"][0]["target"] == "reply"
        report.completed = True
    finally:
        with Session(env["engine"]) as db:
            created = list(db.scalars(sa.select(UserCanvas.id).where(owned)))
            db.execute(sa.delete(UserCanvasVersion).where(UserCanvasVersion.user_canvas_id.in_(created + [canvas])))
            db.execute(sa.delete(UserCanvas).where(owned))
            db.commit()
        with Session(env["engine"]) as db:
            assert not db.scalars(sa.select(UserCanvas.id).where(owned)).all()
            assert not db.scalars(sa.select(UserCanvasVersion.id).where(UserCanvasVersion.user_canvas_id.in_(created + [canvas]))).all()
        client.session.close()
        report.contact_sheets()
        report.save()
