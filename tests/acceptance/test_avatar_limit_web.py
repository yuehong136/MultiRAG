"""Check avatar file selection, cancellation and persistence in the actual Web forms."""

import base64
import os
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from PIL import Image
from playwright.sync_api import Locator, Page, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db.db_models import Memory, User
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.agent_tags import tags_http_api
from tests.support.database import scratch_database
from tests.support.product_acceptance import product_web_server

LIMIT = 4 * 1024 * 1024
VIEWPORT = (1320, 900)


def _png() -> bytes:
    data = BytesIO()
    Image.new("RGB", (256, 256), (30, 120, 160)).save(data, format="PNG")
    return data.getvalue()


def _choose(control: Locator, size: int) -> None:
    control.set_input_files({"name": "avatar.png", "mimeType": "image/png", "buffer": _png().ljust(size, b"\x00")})
    expect(control).to_have_value("")


def _reject_large(page: Page, control: Locator) -> None:
    before = page.evaluate("window.avatarReads.length")
    for _ in range(2):
        _choose(control, LIMIT + 1)
        expect(page.locator('[data-sonner-toast][data-type="error"]').last).to_contain_text("4 MB")
        assert page.evaluate("window.avatarReads.length") == before


def _profile(view: WebAcceptance, page: Page) -> str:
    view._navigate(page, "/settings/profile")
    edit = page.get_by_role("button", name="Edit profile", exact=True)
    edit.click()
    control = page.locator('input[type="file"]')
    _reject_large(page, control)
    dialog = page.get_by_role("dialog")
    expect(dialog).to_have_count(0)
    _choose(control, LIMIT - 1)
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect(dialog).to_have_count(0)
    _choose(control, LIMIT)
    image = dialog.locator("img")
    expect(image).to_be_visible()
    assert image.evaluate("async img => { await img.decode(); return img.naturalWidth > 0 }")
    view._screenshot(page, "profile-avatar", "light", VIEWPORT, status="Exact size opens crop after cancellation")
    dialog.get_by_role("button", name="Confirm", exact=True).click()
    page.get_by_role("button", name="Save changes", exact=True).click()
    expect(edit).to_be_visible()
    saved = view.api.request("GET", "/users/me")["avatar"]
    assert isinstance(saved, str) and saved.startswith("data:image/png;base64,")
    with Image.open(BytesIO(base64.b64decode(saved.split(",", 1)[1]))) as crop:
        assert crop.size == (64, 64)
    view._navigate(page, "/settings/profile")
    edit.click()
    expect(page.locator('img[src="' + saved + '"]').first).to_be_visible()
    _reject_large(page, control)
    expect(page.locator('img[src="' + saved + '"]').first).to_be_visible()
    return saved


def _memory_forms(view: WebAcceptance, page: Page, bank: str) -> None:
    view._navigate(page, "/memory")
    page.get_by_role("button", name="Actions for Avatar checks", exact=True).click()
    page.get_by_role("menuitem", name="Edit", exact=True).click()
    dialog = page.get_by_role("dialog")
    control = dialog.locator('input[type="file"]')
    _reject_large(page, control)
    control.set_input_files({"name": "invalid.txt", "mimeType": "text/plain", "buffer": b"text"})
    expect(control).to_have_value("")
    assert page.evaluate("window.avatarReads") == []
    _choose(control, LIMIT)
    expect(dialog.locator('img[src^="data:image/png"]').first).to_be_visible()
    assert page.evaluate("window.avatarReads") == [LIMIT]
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    view._navigate(page, f"/memory/{bank}/settings")
    control = page.locator('input[type="file"]')
    _reject_large(page, control)
    _choose(control, LIMIT - 1)
    assert page.evaluate("window.avatarReads") == [LIMIT - 1]
    expect(page.locator('img[src^="data:image/png"]').first).to_be_visible()
    view._screenshot(page, "memory-avatar", "light", VIEWPORT, status="Oversized file rejected before retry")


def test_avatar_limit_in_profile_and_memory(tmp_path: Path) -> None:
    evidence = Path(os.environ.get("AGENT_RELEASE_EVIDENCE", str(tmp_path))) / "avatar-limit"
    report = Evidence(evidence, mode="full")
    with scratch_database(tmp_path) as engine, tags_http_api(engine, evidence) as env:
        api = ProductAPI(env["base"], env["jwts"][0], uuid4().hex)
        report.secrets.extend(env["jwts"])
        bank, user = uuid4().hex, env["owners"][0]
        try:
            with Session(engine) as db:
                db.add(Memory(id=bank, tenant_id=user, name="Avatar checks", permissions="me", embd_id="controlled", llm_id="controlled"))
                db.commit()
            with product_web_server(env["base"], report) as web, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
                view = WebAcceptance(api, report, web, lambda: None)
                errors: list[str] = []
                with view._context(browser, "light", VIEWPORT, errors) as context:
                    context.add_init_script("""
                        localStorage.setItem('i18n_language', 'en-US')
                        window.avatarReads = []
                        const read = FileReader.prototype.readAsDataURL
                        FileReader.prototype.readAsDataURL = function (file) {
                          window.avatarReads.push(file.size)
                          return read.call(this, file)
                        }
                    """)
                    page = context.new_page()
                    view._observe(page, errors, [])
                    try:
                        saved = _profile(view, page)
                        _memory_forms(view, page, bank)
                        with Session(engine) as db:
                            assert db.get(User, user).avatar == saved
                            assert db.get(Memory, bank).avatar is None
                        assert not errors
                    except BaseException:
                        view._screenshot(page, "avatar-failure", "light", VIEWPORT, status="Last state before failure")
                        raise
            report.completed = True
        finally:
            api.session.close()
            report.contact_sheets()
            report.save()
