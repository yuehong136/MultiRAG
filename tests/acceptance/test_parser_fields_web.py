"""Dataset and document extraction controls persist independently over real HTTP."""

import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import sqlalchemy as sa
from playwright.sync_api import Locator, Page, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db.db_models import LLM, Document, Knowledgebase, LLMFactories, Search
from scripts.acceptance.api import ProductAPI, response_data
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.product_acceptance import product_web_server
from tests.support.registered_model import register_model
from tests.support.rest_document_contract import rest_documents as rest_documents


def _provision(env: dict[str, Any]) -> None:
    with Session(env["engine"]) as db:
        db.merge(LLMFactories(name="Builtin", tags="Text Embedding", status="1"))
        db.merge(LLM(fid="Builtin", llm_name="scratch-embedding", mdl_type="embedding", max_tokens=8192, tags="Text Embedding", status="1"))
        model = register_model(db, tenant_id=env["owners"][0], provider_name="Builtin", model_name="scratch-embedding", model_types=("embedding",), api_key="", max_tokens=8192)
        db.add(model)
        db.flush()
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == env["datasets"][0]).values(tenant_embd_id=model.id, embd_id="scratch-embedding@Builtin"))
        db.commit()


def _focused(field: Locator) -> None:
    # A freshly mounted dialog first restores focus from its action menu.
    # A real click waits for it to settle before traversing with the keyboard.
    field.click()
    field.press("Tab")
    field.page.keyboard.press("Shift+Tab")
    expect(field).to_be_focused()
    field.scroll_into_view_if_needed()
    assert field.evaluate("""node => {
        const { left, right } = node.getBoundingClientRect()
        if (left < 1 || right >= innerWidth) return false
        for (let p = node.parentElement; p; p = p.parentElement) {
          const rect = p.getBoundingClientRect()
          if (getComputedStyle(p).overflowX !== 'visible' && (left <= rect.left || right >= rect.right)) return false
        }
        return true
    }""")


def _fields(page: Page, *, document: bool, saved: bool) -> None:
    scope = page.get_by_role("dialog") if document else page.locator("body")
    main = scope.get_by_role("textbox", name=re.compile("文本分段标识符" if document else "Text segmentation delimiter"))
    expect(main).to_be_visible()
    budget = scope.get_by_role("spinbutton", name="建议文本块大小" if document else "Recommended chunk size", exact=True)
    if not saved:
        budget.fill("97")
        budget.press("Tab")
    expect(budget).to_have_value("97")
    advanced = scope.locator('[data-advanced-options] > [data-slot="collapsible-trigger"]').first
    if not document and advanced.get_attribute("aria-expanded") != "true":
        advanced.press("Enter")
    checkbox = scope.get_by_role("switch", name="子分块用于检索" if document else "Use child chunks for retrieval")
    if not saved and checkbox.get_attribute("aria-checked") != "true":
        checkbox.press("Space")
    child = scope.get_by_role("textbox", name=re.compile("子分隔符" if document else "Child delimiter"))
    for field, expected in [(main, r"\r\n~`END``🧪🧪`~" if document else r"\r\n|`END``🧪🧪`|"), (child, r"\t:" if document else r"\t;")]:
        _focused(field)
        if not saved:
            field.fill(expected)
            field.press("Tab")
        expect(field).to_have_value(expected)
    preview = scope.locator("output").filter(has_text="🧪🧪")
    expect(preview.locator("code")).to_have_text(["END", "🧪🧪", "↵", "~" if document else "|"])
    for name, limit in [("自动关键词提取" if document else "Auto keyword extraction", 32 if document else 30), ("自动问题提取" if document else "Auto question extraction", 10)]:
        field = scope.get_by_role("spinbutton", name=name, exact=True)
        expect(field).to_have_attribute("max", str(limit))
        if not saved:
            field.fill("0")
            field.press("ArrowUp")
            expect(field).to_have_value("1")
            field.fill("999")
            field.press("Tab")
        expect(field).to_have_value(str(limit))
        assert field.evaluate(
            """(input, mobile) => {
          const label = input.labels[0].getBoundingClientRect()
          const box = input.getBoundingClientRect()
          return mobile ? label.bottom <= box.top : label.top < box.bottom && label.bottom > box.top
        }""",
            document,
        )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_extraction_ranges_and_delimiters(rest_documents: dict[str, Any], tmp_path: Path) -> None:
    env = rest_documents
    _provision(env)
    client = ProductAPI(env["base"], env["jwt"][0], env["datasets"][0])
    report = Evidence(Path(os.environ.get("MULTIRAG_D_EVIDENCE_DIR", tmp_path)) / "parser-fields", mode="full")
    report.secrets.append(client.token)
    try:
        with product_web_server(client.base, report) as web, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, web, lambda: None)
            for theme, size, locale in [("light", (1400, 970), "en-US"), ("dark", (412, 915), "zh-CN")]:
                document = theme == "dark"
                doc_id = client.upload("scoped-controls.txt") if document else None
                route = f"/knowledge/{client.dataset}/" + ("documents" if document else "settings")
                endpoint = f"/datasets/{client.dataset}" + (f"/documents/{doc_id}" if document else "")
                errors: list[str] = []
                with view._context(browser, theme, size, errors) as context:
                    context.add_init_script(f"localStorage.setItem('i18n_language','{locale}')")
                    context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                    page = context.new_page()
                    view._observe(page, errors, [])
                    try:
                        view._navigate(page, route)
                        for saved in (False, True):
                            if document:
                                page.get_by_role("button", name="scoped-controls.txt 的更多操作", exact=True).click()
                                page.get_by_role("menuitem", name="配置解析方式", exact=True).click()
                            else:
                                name = page.locator('input[name="name"]')
                                expect(name).to_have_attribute("aria-required", "true")
                                assert name.evaluate("el => el.labels.length===1 && el.labels[0].textContent.split('*').length===2")
                                if not saved:
                                    original = name.input_value()
                                    save_button = page.get_by_role("button", name="Save", exact=True)
                                    save_button.wait_for()
                                    name.fill("   ")
                                    save_button.click()
                                    expect(name).to_have_attribute("aria-invalid", "true")
                                    name.fill(original)
                            _fields(page, document=document, saved=saved)
                            if saved:
                                preview = page.locator("output").filter(has_text="🧪🧪")
                                preview.evaluate("e=>e.scrollIntoView({block:'center',behavior:'instant'})")
                                expect(preview).to_be_in_viewport()
                                view._screenshot(page, "delimiter-preview", theme, size, status="Normalized delimiter order on reopen")
                                target = page.get_by_role("spinbutton", name="自动问题提取" if document else "Auto question extraction", exact=True)
                                target.focus()
                                target.evaluate("e=>e.scrollIntoView({block:'center',behavior:'instant'})")
                                expect(target).to_be_in_viewport()
                                view._screenshot(page, "parser-fields", theme, size, status="Saved settings read back on reopen")
                                break
                            with page.expect_response(lambda r: r.request.method == ("PATCH" if document else "PUT") and urlsplit(r.url).path.endswith(endpoint), timeout=10000) as saved_request:
                                page.get_by_role("button", name="保存" if document else "Save", exact=True).click()
                            response = saved_request.value
                            response_data(response.json(), label="Parser fields", http_status=response.status)
                            with Session(env["engine"]) as db:
                                row = db.get(Document, doc_id) if document else db.get(Knowledgebase, client.dataset)
                                assert row is not None
                                config = row.parser_config
                                assert config["chunk_token_num"] == 97
                                assert config["auto_keywords"] == (32 if document else 30)
                                assert config["auto_questions"] == 10 and config["delimiter"] == ("\r\n~`END``🧪🧪`~" if document else "\r\n|`END``🧪🧪`|")
                                assert config["parent_child"]["children_delimiter"] == ("\t:" if document else "\t;")
                            page.reload(wait_until="networkidle")
                        assert not errors, errors
                    except Exception:
                        view._screenshot(page, "failed", theme, size, status="Failed")
                        raise
        report.completed = True
    finally:
        client.session.close()
        report.contact_sheets()
        report.save()


def test_search_language_labels_keep_english_values(rest_documents: dict[str, Any], tmp_path: Path) -> None:
    env = rest_documents
    client = ProductAPI(env["base"], env["jwt"][0], env["datasets"][0])
    report = Evidence(Path(os.environ.get("MULTIRAG_D_EVIDENCE_DIR", tmp_path)) / "search-languages", mode="full")
    report.secrets.append(client.token)
    try:
        created = client.request("POST", "/searches", json={"name": "Research languages", "search_config": {"kb_ids": [client.dataset], "cross_languages": ["French"]}})
        search_id = created["search_id"]
        with product_web_server(client.base, report) as web, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, web, lambda: None)
            errors: list[str] = []
            size = (1400, 940)
            with view._context(browser, "light", size, errors) as context:
                context.add_init_script("localStorage.setItem('i18n_language','en-US')")
                context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                page = context.new_page()
                view._observe(page, errors, [])
                try:
                    view._navigate(page, f"/search/{search_id}")
                    page.get_by_role("button", name="Search settings", exact=True).click()
                    languages = page.get_by_role("combobox", name="Cross-language retrieval", exact=True)
                    expect(languages).to_contain_text("French")
                    languages.scroll_into_view_if_needed()
                    view._screenshot(page, "languages-en", "light", size, status="Stored French value")
                    page.evaluate("async () => { const { setProductLanguage } = await import('/src/locales/i18n.ts'); await setProductLanguage('zh-CN'); }")
                    translated = page.get_by_role("combobox", name="跨语言翻译", exact=True)
                    expect(translated).to_contain_text("法语")
                    translated.click()
                    page.get_by_text("荷兰语", exact=True).click()
                    expect(translated).to_contain_text("荷兰语")
                    if translated.get_attribute("aria-expanded") == "true":
                        page.keyboard.press("Escape")
                    view._screenshot(page, "languages-zh", "light", size, status="Dutch added after switching to Chinese")
                    with page.expect_response(lambda r: r.request.method == "PUT" and urlsplit(r.url).path.endswith("/searches/" + search_id), timeout=10000) as saved:
                        page.get_by_role("button", name="保存配置", exact=True).click()
                    response_data(saved.value.json(), label="Search language", http_status=saved.value.status)
                    with Session(env["engine"]) as db:
                        search = db.get(Search, search_id)
                        assert search is not None and search.search_config["cross_languages"] == ["French", "Dutch"]
                    page.reload(wait_until="networkidle")
                    page.get_by_role("button", name="Search settings", exact=True).click()
                    expect(languages).to_contain_text("French")
                    expect(languages).to_contain_text("Dutch")
                    assert not errors, errors
                except Exception:
                    view._screenshot(page, "failed", "light", size, status="Failed")
                    raise
        report.completed = True
    finally:
        client.session.close()
        report.contact_sheets()
        report.save()
