"""Measure Word paragraph layout through the authorized, sandboxed preview."""

import base64
import hashlib
import io
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import requests
import sqlalchemy as sa
from docx import Document as WordDocument
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml.ns import qn
from docx.shared import Pt
from playwright.sync_api import Page, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db.db_models import Document, Knowledgebase
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.product_acceptance import product_web_server
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api

DESKTOP = (1440, 960)
PHONE = (390, 844)


def _document() -> bytes:
    doc = WordDocument()
    for spacing in doc.styles.element.xpath("./w:docDefaults/w:pPrDefault/w:pPr/w:spacing"):
        for attr in ("w:line", "w:lineRule"):
            spacing.attrib.pop(qn(attr), None)
    doc.styles["Normal"].font.size = Pt(14)
    doc.add_paragraph("连续中文行距测试。日本語の表示と한국어 문장을 확인합니다。" * 9)
    styled = doc.styles.add_style("Double", WD_STYLE_TYPE.PARAGRAPH)
    styled.paragraph_format.line_spacing = 2.0
    doc.add_paragraph("样式双倍行距。日本語の表示。한국어 문장。" * 4, style=styled)
    doc.add_paragraph("指定段落间距。" * 19).paragraph_format.line_spacing = 1.75
    mixed = doc.add_paragraph("文本和图像")
    mixed.add_run("中日韓").font.size = Pt(24)
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
    mixed.add_run().add_picture(io.BytesIO(png), width=Pt(16))
    doc.add_page_break()
    for i in range(40):
        doc.add_paragraph(f"第 {i + 1} 行：多页长文中的实际内容。")
    doc.add_paragraph("文档末尾 End of document")
    output = io.BytesIO()
    doc.save(output)
    return output.getvalue()


def _measure(page: Page) -> dict[str, Any]:
    frame = page.frame_locator('iframe[sandbox="allow-same-origin"]')
    paragraphs = frame.locator(".docx-wrapper p")
    expect(paragraphs.first).to_contain_text("连续中文")
    return paragraphs.evaluate_all("""async paragraphs=>{
      const doc=paragraphs[0].ownerDocument
      await doc.fonts.ready
      await Promise.all(Array.from(doc.images,img=>img.decode()))
      const measure=p=>{
        const style=getComputedStyle(p)
        const range=doc.createRange()
        range.selectNodeContents(p.querySelector('span')??p)
        const rects=Array.from(range.getClientRects())
        const lines=[...new Set(rects.map(r=>r.top))]
        return {height:style.lineHeight,size:parseFloat(style.fontSize),lines:lines.length,
          pitch:lines[1]-lines[0], glyphHeight:rects[0]?.height}
      }
      const mixed=paragraphs.find(p=>p.textContent.startsWith('文本和图像'))
      return {regular:measure(paragraphs[0]),styled:measure(paragraphs[1]),direct:measure(paragraphs[2]),
        zoom:parseFloat(getComputedStyle(doc.body).zoom),
        image:doc.images[0]?.getBoundingClientRect().width,
        embedded: doc.images[0]?.src.startsWith('data:image/'),
        mixedSize: Math.max(...Array.from(mixed.querySelectorAll('span'),span=>parseFloat(getComputedStyle(span).fontSize))),
        sections:doc.querySelectorAll('section').length}
    }""")


def test_docx_cjk_layout_with_explicit_styles(runtime_upload_api: dict[str, Any]) -> None:
    env = runtime_upload_api
    dataset, identifier = uuid4().hex, uuid4().hex
    report = Evidence(Path(os.environ.get("MULTIRAG_D_EVIDENCE_DIR", Path(env["record_path"]).parent)) / "word", mode="full")
    client = ProductAPI(env["base"], env["jwt"], dataset)
    report.secrets.append(client.token)
    errors: list[str] = []
    measurements: list[dict[str, Any]] = []
    report.metadata["measurements"] = measurements
    report.save()
    owner = env["owners"][0]
    doc = _document()
    digest = hashlib.sha256(doc).hexdigest()
    path = f"/api/v1/documents/{identifier}/preview"
    env["journal"].event("reserve-docx-preview", dataset=dataset, document=identifier, sha256=digest)
    try:
        with Session(env["engine"]) as db:
            db.add(Knowledgebase(id=dataset, tenant_id=owner, name="Editorial", embd_id="", created_by=owner))
            db.add(Document(id=identifier, kb_id=dataset, name="Typography.docx", location=identifier, parser_id="naive", type="doc", created_by=owner))
            db.commit()
        env["storage_adapter"].put(dataset, identifier, doc)
        denied = requests.get(env["base"] + path, timeout=30)
        assert denied.status_code != 200 or denied.json().get("code") != 0
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            for theme, viewport in (("light", DESKTOP), ("dark", PHONE)):
                with view._context(browser, theme, viewport, errors) as context:
                    context.add_init_script("localStorage.setItem('i18n_language','en-US')")
                    page = context.new_page()
                    view._observe(page, errors, [])
                    external: list[str] = []
                    page.on("request", lambda request: external.append(request.resource_type) if request.frame.parent_frame and urlsplit(request.url).scheme in ("http", "https") else None)
                    try:
                        with page.expect_response(lambda response: urlsplit(response.url).path == path) as received:
                            page.goto(f"{base}/document/{identifier}/preview?extension=docx&name=Typography.docx&dataset={dataset}", wait_until="networkidle")
                        assert received.value.status == 200 and hashlib.sha256(received.value.body()).hexdigest() == digest
                        original = _measure(page)
                        measurements.append(original)
                        view._screenshot(page, "paragraphs", theme, viewport, status="Default CJK text, authored spacing and inline picture")
                        page.get_by_role("button", name="Zoom in", exact=True).click()
                        after = _measure(page)
                        measurements.append(after)
                        assert after["zoom"] > original["zoom"]
                        last = page.frame_locator('iframe[sandbox="allow-same-origin"]').get_by_text("文档末尾 End of document")
                        last.scroll_into_view_if_needed()
                        expect(last).to_be_in_viewport()
                        assert not external
                        view._screenshot(page, "end", theme, viewport, status="Last paragraph after zoom")
                    except BaseException:
                        view._screenshot(page, "failure", theme, viewport, status="Last state before failure")
                        raise
        assert not errors
        for item in measurements:
            assert item["sections"] >= 2 and item["image"] > 0 and item["embedded"] and item["mixedSize"] >= 32, item
            for name, factor in (("regular", 1.3), ("styled", 2.0), ("direct", 1.75)):
                m = item[name]
                assert m["height"] != "normal" and abs(float(m["height"].removesuffix("px")) / m["size"] - factor) < 0.01, item
                assert m["lines"] >= 2 and m["pitch"] >= m["glyphHeight"] - 0.5, item
        assert hashlib.sha256(env["storage_adapter"].get_bytes(dataset, identifier)).hexdigest() == digest
        report.completed = True
    finally:
        with Session(env["engine"]) as db:
            db.execute(sa.delete(Document).where(Document.id == identifier))
            db.execute(sa.delete(Knowledgebase).where(Knowledgebase.id == dataset))
            db.commit()
        with Session(env["engine"]) as db:
            assert db.get(Document, identifier) is None and db.get(Knowledgebase, dataset) is None
        client.session.close()
        report.contact_sheets()
        report.save()
