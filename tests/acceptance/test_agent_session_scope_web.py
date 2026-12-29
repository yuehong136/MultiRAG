"""Exercise saved-title search, full-list export and personal history on a real Web build."""

import csv
import io
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import sqlalchemy as sa
from playwright.sync_api import Page, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db import UserTenantRole
from api.db.db_models import API4Conversation, UserCanvas, UserTenant
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.agent_tags import tags_http_api
from tests.support.database import scratch_database
from tests.support.product_acceptance import product_web_server
from tests.support.resource_journal import ResourceJournal

DESKTOP = (1440, 960)
PHONE = (390, 844)
SEARCH = "Search by session ID or title"


def _open(page: Page, base: str, canvas: str, query: str = "") -> None:
    page.goto(f"{base}/agents/log?canvas={canvas}{query}", wait_until="networkidle", timeout=45000)
    expect(page.get_by_placeholder(SEARCH)).to_be_visible()
    page.evaluate("document.fonts.ready")


def _owner(view: WebAcceptance, page: Page, base: str, canvas: str, ids: list[str]) -> None:
    _open(page, base, canvas)
    sessions = page.get_by_role("list", name="Sessions")
    expect(sessions.get_by_text("Record 000", exact=True)).to_be_visible()
    expect(sessions.get_by_role("listitem")).to_have_count(12)
    expect(sessions).not_to_contain_text("body-only")
    page.get_by_role("button", name="Next", exact=True).press("Enter")
    expect(sessions.get_by_text("Record 012", exact=True)).to_be_visible()
    search = page.get_by_placeholder(SEARCH)
    search.fill("body-only")
    search.press("Enter")
    expect(page.get_by_text("No runs yet", exact=True)).to_be_visible()
    search.fill(ids[101])
    search.press("Enter")
    expect(sessions.get_by_text("Record 101", exact=True)).to_be_visible()
    expect(sessions.get_by_role("listitem")).to_have_count(1)
    _open(page, base, canvas, "&keywords=Record&source=agent&status=err&user=visitor")
    expect(sessions.get_by_role("listitem")).to_have_count(2)
    expect(sessions.get_by_text("Record 103", exact=True)).to_be_visible()
    expect(sessions.get_by_text("Record 104", exact=True)).to_be_visible()
    expect(page.get_by_text("1–2 / 2", exact=True)).to_be_visible()
    view._screenshot(page, "owner-log", "light", DESKTOP, status="Matched only two late-page runs before applying pagination")
    with page.expect_download() as result:
        page.get_by_role("button", name="Export", exact=True).press("Enter")
    download = result.value
    try:
        rows = list(csv.DictReader(io.StringIO(download.path().read_text(encoding="utf-8-sig"))))
        assert [row["id"] for row in rows] == ids[-2:]
        assert [row["session_title"] for row in rows] == ["Record 103", "Record 104"]
        assert all("body-only" in row["conversation_detail"] for row in rows)
    finally:
        download.delete()
    _open(page, base, canvas, "&status=err")
    expect(sessions.get_by_role("listitem")).to_have_count(3)
    _open(page, base, canvas, "&page=20")
    expect(page.get_by_text("No runs yet", exact=True)).to_be_visible()


def _personal(view: WebAcceptance, page: Page, base: str, canvas: str) -> None:
    _open(page, base, canvas, "&user=other&status=run")
    sessions = page.get_by_role("list", name="Sessions")
    expect(sessions.get_by_role("listitem")).to_have_count(1)
    expect(sessions.get_by_text("Record 104", exact=True)).to_be_visible()
    expect(sessions).not_to_contain_text("Duration")
    expect(sessions).not_to_contain_text("Record 103")
    expect(page.get_by_role("button", name="Export", exact=True)).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth<=window.innerWidth")
    view._screenshot(page, "personal-log", "light", PHONE, status="One personal summary without export or hidden detail fields")
    sessions.get_by_role("button").press("Enter")
    expect(page.get_by_text("body-only 104", exact=True).first).to_be_visible()


def test_agent_run_scope_and_export(tmp_path: Path) -> None:
    evidence = Path(os.environ.get("AGENT_RELEASE_EVIDENCE", tmp_path)) / "session-scope"
    with scratch_database(tmp_path) as engine, tags_http_api(engine, evidence) as env:
        _check_scope(env, evidence)


def _check_scope(env: dict[str, Any], evidence: Path) -> None:
    owner, member = env["owners"][:2]
    canvas, membership = uuid4().hex, uuid4().hex
    ids = sorted([uuid4().hex for _ in range(105)], reverse=True)
    report = Evidence(evidence, mode="full")
    report.secrets.extend(env["jwts"])
    report.save()
    ResourceJournal("Session history").event("reserve-scope", canvas=canvas, member=membership, sessions=ids)
    errors: list[str] = []
    queries: list[dict[str, list[str]]] = []
    try:
        with Session(env["engine"]) as db:
            db.add(UserTenant(id=membership, user_id=member, tenant_id=owner, role=UserTenantRole.NORMAL, invited_by=owner))
            db.add(UserCanvas(id=canvas, user_id=owner, title="Reading notes", permission="team", canvas_category="agent_canvas", dsl={"components": {}, "history": []}))
            for i, identity in enumerate(ids):
                db.add(
                    API4Conversation(
                        id=identity,
                        dialog_id=canvas,
                        user_id=member if i == 104 else owner,
                        source="agent",
                        name=f"Record {i:03d}",
                        message=[{"role": "user", "content": f"body-only {i}"}, {"role": "assistant", "content": "Answer"}],
                        exp_user_id="visitor" if i != 102 else "other",
                        errors="Processing failed" if i >= 102 else "",
                        dsl={},
                    )
                )
            db.flush()
            db.execute(sa.update(API4Conversation).where(API4Conversation.dialog_id == canvas).values(update_time=1790000000000))
            db.commit()
        with Session(env["engine"]) as db:
            assert list(db.scalars(sa.select(API4Conversation.id).where(API4Conversation.dialog_id == canvas).order_by(API4Conversation.update_time.desc(), API4Conversation.id.desc()))) == ids
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            for actor, size in enumerate([DESKTOP, PHONE]):
                client = ProductAPI(env["base"], env["jwts"][actor], canvas)
                try:
                    view = WebAcceptance(client, report, base, lambda: None)
                    with view._context(browser, "light", size, errors) as context:
                        context.add_init_script("localStorage.setItem('i18n_language','en-US')")
                        page = context.new_page()
                        view._observe(page, errors, [])
                        page.on("request", lambda req: queries.append(parse_qs(urlsplit(req.url).query, keep_blank_values=True)) if urlsplit(req.url).path.endswith(f"/{canvas}/sessions") else None)
                        try:
                            if actor:
                                _personal(view, page, base, canvas)
                            else:
                                _owner(view, page, base, canvas, ids)
                        except Exception:
                            view._screenshot(page, "failure", "light", size, status="Unexpected session behavior")
                            raise
                finally:
                    client.session.close()
        assert not errors, errors
        assert all("exp_user_id" not in q for q in queries)
        assert any(q.get("page_size") == ["100"] and q.get("page") == ["2"] for q in queries)
        assert any(q.get("keywords") == ["body-only"] for q in queries)
        report.completed = True
    finally:
        with Session(env["engine"]) as db:
            db.execute(sa.delete(API4Conversation).where(API4Conversation.dialog_id == canvas))
            db.execute(sa.delete(UserCanvas).where(UserCanvas.id == canvas))
            db.execute(sa.delete(UserTenant).where(UserTenant.id == membership))
            db.commit()
        with Session(env["engine"]) as db:
            assert not db.scalars(sa.select(API4Conversation.id).where(API4Conversation.dialog_id == canvas)).all()
            assert db.get(UserCanvas, canvas) is None and db.get(UserTenant, membership) is None
        report.contact_sheets()
        report.save()
