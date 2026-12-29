"""Count, clear and restore nested metadata filters on the actual document list."""

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
import sqlalchemy as sa
from playwright.sync_api import Page, Response, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db.db_models import Document, DocumentMetadata, Knowledgebase
from api.db.services.doc_metadata_service import DocMetadataService
from api.db.services.metadata_store_sql import SqlMetadataStore
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.product_acceptance import product_web_server
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api

VIEWPORT = (1440, 960)


def _exercise(page: Page, view: WebAcceptance, dataset: str) -> None:
    route = f"/api/v1/datasets/{dataset}/documents"

    def list_response(response: Response) -> bool:
        url = urlsplit(response.url)
        return url.path == route and parse_qs(url.query).get("type") != ["filter"] and response.request.method == "GET"

    view._navigate(page, f"/knowledge/{dataset}/documents")
    chip = page.locator('[data-filter-key="metadata"]')
    expect(chip).to_be_visible()
    dialog = page.get_by_role("dialog", name="Metadata", exact=True)

    def field(name: str, value: str) -> None:
        button = dialog.locator("button[aria-expanded]").filter(has_text=name)
        if button.get_attribute("aria-expanded") == "false":
            button.click()
        dialog.get_by_text(value, exact=True).click()

    chip.press("Enter")
    field("author", "Ada")
    field("topic", "Search")
    with page.expect_response(list_response) as loaded:
        dialog.get_by_role("button", name="Confirm", exact=True).click()
    query = parse_qs(urlsplit(loaded.value.url).query)
    assert json.loads(query["metadata"][0]) == {"author": ["Ada"], "topic": ["Search"]}
    assert query["page"] == ["1"] and loaded.value.json()["data"]["total"] == 1
    expect(chip).to_contain_text("2")
    expect(page.get_by_text("Research.txt", exact=True).first).to_be_visible()
    expect(page.get_by_text("Other.txt", exact=True)).to_have_count(0)
    view._screenshot(page, "two-fields", "light", VIEWPORT, status="Two selected values, one matching document")
    keywords = page.get_by_placeholder("Search documents...")
    with page.expect_response(list_response) as searched:
        keywords.fill("Other")
    assert searched.value.json()["data"]["total"] == 0
    expect(chip).to_contain_text("2")
    chip.click()
    field("author", "Ada")
    with page.expect_response(list_response) as removed:
        dialog.get_by_role("button", name="Confirm", exact=True).click()
    assert json.loads(parse_qs(urlsplit(removed.value.url).query)["metadata"][0]) == {"topic": ["Search"]}
    expect(chip).to_have_text("Metadata1")
    expect(page.get_by_text("Other.txt", exact=True).first).to_be_visible()
    page.get_by_role("button", name="Clear filters", exact=True).first.click()
    expect(chip).to_have_text("Metadata")
    page.go_back()
    expect(chip).to_have_text("Metadata1")
    page.go_back()
    expect(chip).to_contain_text("2")
    page.go_forward()
    expect(chip).to_have_text("Metadata1")
    page.evaluate("""() => {
      const current = history.state
      history.replaceState({...current,usr:{...current.usr,documentMetadata:{author:null,missing:[],topic:['Search']}}},'')
    }""")
    page.reload(wait_until="networkidle")
    expect(chip).to_have_text("Metadata1")
    expect(page.get_by_text("Other.txt", exact=True).first).to_be_visible()
    view._screenshot(page, "restored", "light", VIEWPORT, status="The valid restriction survives a damaged history field")


def test_document_metadata_filter_history(runtime_upload_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = runtime_upload_api
    monkeypatch.setattr(DocMetadataService, "_store", staticmethod(SqlMetadataStore))
    dataset = uuid4().hex
    documents = [uuid4().hex for _ in range(3)]
    owner = env["owners"][0]
    report = Evidence(Path(os.environ.get("MULTIRAG_D_EVIDENCE_DIR", Path(env["record_path"]).parent)) / "document-history", mode="full")
    client = ProductAPI(env["base"], env["jwt"], dataset)
    report.secrets.append(client.token)
    report.save()
    errors: list[str] = []
    env["journal"].event("reserve-filter-documents", dataset=dataset, documents=documents)
    try:
        with Session(env["engine"]) as db:
            db.add(Knowledgebase(id=dataset, tenant_id=owner, name="Reading room", embd_id="", created_by=owner))
            for doc, (title, author, topic) in zip(documents, [("Research", "Ada", "Search"), ("Other", "Grace", "Search"), ("Digest", "Ada", "Databases")], strict=True):
                db.add(Document(id=doc, kb_id=dataset, created_by=owner, name=title + ".txt", parser_id="naive", type="txt", suffix="txt", run="3"))
                db.add(DocumentMetadata(id=doc, kb_id=dataset, tenant_id=owner, meta_fields={"author": [author], "topic": [topic]}))
            db.commit()
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            with view._context(browser, "light", VIEWPORT, errors) as context:
                context.add_init_script("localStorage.setItem('i18n_language','en-US')")
                page = context.new_page()
                view._observe(page, errors, [])
                try:
                    _exercise(page, view, dataset)
                except BaseException:
                    view._screenshot(page, "failure", "light", VIEWPORT, status="Last state before failure")
                    raise
        assert not errors
        report.completed = True
    finally:
        with Session(env["engine"]) as db:
            db.execute(sa.delete(DocumentMetadata).where(DocumentMetadata.id.in_(documents)))
            db.execute(sa.delete(Document).where(Document.id.in_(documents)))
            db.execute(sa.delete(Knowledgebase).where(Knowledgebase.id == dataset))
            db.commit()
        with Session(env["engine"]) as db:
            assert db.get(Knowledgebase, dataset) is None
            for model in (DocumentMetadata, Document):
                assert not db.scalars(sa.select(model.id).where(model.id.in_(documents))).all()
        client.session.close()
        report.contact_sheets()
        report.save()
