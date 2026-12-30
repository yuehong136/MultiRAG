"""Only confirmed file links may change, even while other links are being added."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import sqlalchemy as sa
from playwright.sync_api import Request, expect, sync_playwright
from sqlalchemy.orm import Session

from api.apps.services import file_convert_service
from api.db.db_models import Document, File, File2Document, Knowledgebase
from api.db.services.file_service import FileService
from common import settings
from common.constants import FileSource
from core.nlp.search import index_name_one
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.product_acceptance import product_web_server
from tests.support.rest_document_contract import rest_documents as rest_documents
from tests.support.runtime_upload import read_object


def test_file_links_review_and_readback(rest_documents: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = rest_documents
    owner = env["owners"][0]
    source = env["datasets"][0]
    target, concurrent, file_id = [uuid4().hex for _ in range(3)]
    filename = "Northwind-2026-operations-and-field-research-notes.txt"
    data = b"Controlled research document"
    # Milvus uses the dataset name as part of its physical collection name.
    names = {source: "Research_notes", target: "Customer_communications", concurrent: "Shared_working_group"}
    for name in names.values():
        collection = index_name_one(owner, name)
        assert not settings.docStoreConn.has_collection(collection)
        env["journal"].event("reserve-index", collection=collection)
        env["collections"].append(collection)
    engine = env["engine"]

    @contextmanager
    def owned_session() -> Iterator[Session]:
        with Session(engine) as db:
            yield db

    monkeypatch.setattr(file_convert_service, "db_connection", owned_session)
    with owned_session() as db:
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == source).values(name=names[source]))
        for identifier in (target, concurrent):
            db.add(Knowledgebase(id=identifier, tenant_id=owner, created_by=owner, name=names[identifier], embd_id="scratch", parser_id="naive", parser_config={}))
        db.commit()
        root = FileService.get_root_folder(db, owner)["id"]
        FileService.init_knowledgebase_docs(db, root, owner)
        db.add(File(id=file_id, parent_id=root, tenant_id=owner, created_by=owner, type="doc", name=filename, location=file_id, size=len(data), source_type=FileSource.LOCAL))
        db.commit()
        settings.STORAGE_IMPL.put(root, file_id, data)
        file_convert_service.convert_files(db, [file_id], [source], owner, "add")

    def associations() -> dict[str, str]:
        with owned_session() as reader:
            links = reader.execute(sa.select(Document.kb_id, Document.id).join(File2Document, Document.id == File2Document.document_id).where(File2Document.file_id == file_id)).all()
            found = {entry.kb_id: entry.id for entry in links}
            assert len(found) == len(links)
            counts = reader.execute(sa.select(Knowledgebase.id, Knowledgebase.doc_num).where(Knowledgebase.id.in_(names.keys()))).all()
            assert dict(counts) == {kb: int(kb in found) for kb in names}
            assert set(reader.scalars(sa.select(Document.id).where(Document.kb_id.in_(names.keys())))) == set(found.values())
        assert read_object(env["storage"], env["bucket"], f"{root}/{file_id}") == data
        return found

    assert set(associations()) == {source}
    client = ProductAPI(env["base"], env["jwt"][0], source)
    report = Evidence(Path(os.environ.get("MULTIRAG_D_EVIDENCE_DIR", tmp_path)) / "file-links", mode="full")
    report.secrets.append(client.token)
    report.save()
    try:
        with product_web_server(client.base, report) as web, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, web, lambda: None)
            for theme, size, locale, old, new in [("light", (1360, 930), "en-US", source, target), ("dark", (390, 844), "zh-CN", target, source)]:
                wide = theme == "light"
                errors: list[str] = []
                writes: list[tuple[str, dict[str, Any]]] = []

                def observe(request: Request) -> None:
                    parts = urlsplit(request.url)
                    if request.method == "POST" and (parts.path.startswith("/api/v1/files/") or parts.path == "/api/v1/file/convert"):
                        writes.append((parts.path + "?" + parts.query, request.post_data_json))

                with view._context(browser, theme, size, errors) as context:
                    context.add_init_script(f"localStorage.setItem('i18n_language', '{locale}')")
                    context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                    page = context.new_page()
                    view._observe(page, errors, [])
                    page.on("request", observe)
                    try:
                        view._navigate(page, f"/knowledge/{source}/documents")
                        menu = page.get_by_role("button", name="Add document" if wide else "添加文档", exact=True)
                        expect(menu).to_be_enabled(timeout=25000)
                        menu.press("Enter")
                        with page.expect_response(lambda response: urlsplit(response.url).path == "/api/v1/files" and response.request.method == "GET", timeout=30000) as listing:
                            page.get_by_role("menuitem", name="From existing files" if wide else "从已有文件添加", exact=True).click()
                        assert listing.value.ok and any(row["id"] == file_id for row in listing.value.json()["data"]["files"])
                        dialog = page.get_by_role("dialog")
                        manage = dialog.get_by_role("button", name=f"Manage links for {filename}" if wide else f"管理 {filename} 的关联", exact=True)
                        expect(manage).to_be_enabled(timeout=25000)
                        manage.press("Enter")
                        search = dialog.get_by_role("searchbox")
                        expect(search).to_be_focused()
                        previous = dialog.get_by_role("checkbox", name=("Link to " if wide else "关联到 ") + names[old], exact=True)
                        expect(previous).to_be_checked()
                        search.fill(names[new].split("_")[0])
                        choice = dialog.get_by_role("checkbox", name=names[new], exact=True)
                        expect(choice).to_be_enabled()
                        choice.press("Space")
                        previous.press("Space")
                        expect(previous).not_to_be_checked()
                        assert not writes
                        view._screenshot(page, "selection", theme, size, status="Named links retained across a filtered search")
                        dialog.get_by_role("button", name="Review changes (2)" if wide else "查看变更（2）", exact=True).press("Enter")
                        expect(dialog).to_contain_text("parsing results" if wide else "解析结果")
                        expect(dialog).to_contain_text(names[old])
                        expect(dialog).to_contain_text(names[new])
                        assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
                        assert not writes
                        view._screenshot(page, "review", theme, size, status="One addition and one explicit deletion")
                        if wide:
                            # A renamed file invalidates the review before any POST.
                            rename = sa.update(File).where(File.id == file_id)
                            with engine.begin() as db:
                                assert db.execute(rename.values(name="Changed.txt")).rowcount == 1
                            dialog.get_by_role("button", name="Apply changes", exact=True).press("Enter")
                            expect(dialog).to_contain_text("could not be confirmed", timeout=20000)
                            assert not writes and set(associations()) == {source}
                            with engine.begin() as db:
                                assert db.execute(rename.values(name=filename)).rowcount == 1
                            dialog.get_by_role("button", name="Check current links", exact=True).click()
                            dialog.get_by_role("button", name="Review changes (2)", exact=True).click()
                            with owned_session() as db:
                                file_convert_service.convert_files(db, [file_id], [concurrent], owner, "add")
                        before = associations()
                        assert set(before) == {old, concurrent}
                        dialog.get_by_role("button", name="Apply changes" if wide else "确认变更", exact=True).press("Enter")
                        expect(dialog).to_contain_text("Knowledge base links updated." if wide else "知识库关联已更新。", timeout=15000)
                        expect(manage).to_be_focused()
                        assert writes == [("/api/v1/files/link-to-datasets?mode=replace", {"file_ids": [file_id], "kb_ids": [new], "remove_kb_ids": [old]})]
                        current = associations()
                        assert set(current) == {new, concurrent} and current[concurrent] == before[concurrent]
                        assert not errors, errors
                    except Exception:
                        view._screenshot(page, "failure", theme, size, status="Failed")
                        raise
        report.completed = True
    finally:
        client.session.close()
        report.contact_sheets()
        report.save()
