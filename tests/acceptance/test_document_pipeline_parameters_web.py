"""Edit a document's pipeline without changing its dataset or the shared canvas."""

import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from playwright.sync_api import Request, expect, sync_playwright
from sqlalchemy.orm import Session

from api.apps.services.canvas_replica_service import CanvasReplicaService
from api.db.db_models import Document, Knowledgebase, UserCanvas
from core.utils.redis_conn import REDIS_CONN
from scripts.acceptance.api import ProductAPI, response_data
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.document_parser_update import definition
from tests.support.product_acceptance import product_web_server
from tests.support.rest_document_contract import rest_documents as rest_documents


def test_document_pipeline_parameters_round_trip(rest_documents: dict[str, Any], tmp_path: Path) -> None:
    env = rest_documents
    owner, pipeline = env["owners"][0], uuid4().hex
    client = ProductAPI(env["base"], env["jwt"][0], env["datasets"][0])
    report = Evidence(Path(os.environ.get("MULTIRAG_D_EVIDENCE_DIR", tmp_path)) / "document-pipeline", mode="full")
    report.secrets.append(client.token)
    report.metadata.update(embedding="No inference.", limits=["One controlled failure during canvas loading and saving. Real API on retry."])
    graph = definition()
    graph["components"]["Parser"]["obj"]["params"]["setups"]["pdf"] = {"parse_method": "plain_text", "output_format": "json", "suffix": ["pdf"]}
    replica = CanvasReplicaService._replica_key(pipeline, owner, owner)
    assert not REDIS_CONN.REDIS.exists(replica)
    try:
        doc_id = client.upload("chapters.txt")
        path = "/api/v1" + client.path + "/documents"
        with Session(env["engine"]) as db:
            db.add(UserCanvas(id=pipeline, user_id=owner, canvas_category="dataflow_canvas", title="Document flow", dsl=graph))
            doc = db.get_one(Document, doc_id)
            doc.pipeline_id = pipeline
            doc.parser_config = {**doc.parser_config, "TokenChunker": {"chunk_token_size": 213, "delimiters": ["."]}}
            dataset_config = db.get_one(Knowledgebase, client.dataset).parser_config
            db.commit()
        with product_web_server(client.base, report) as web, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, web, lambda: None)
            for theme, viewport, language, initial, target in [("light", (1440, 1000), "en-US", 213, 107), ("dark", (412, 915), "zh-CN", 107, 231)]:
                errors: list[str] = []
                sent: list[Any] = []
                lookups: list[str] = []
                wide = theme == "light"
                with view._context(browser, theme, viewport, errors) as context:
                    context.add_init_script(f"localStorage.setItem('i18n_language', '{language}')")
                    context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                    page = context.new_page()
                    view._observe(page, errors, [])

                    def observe(request: Request) -> None:
                        parsed = urlsplit(request.url)
                        if request.method == "PATCH":
                            assert parsed.path == path + "/" + doc_id
                            sent.append(request.post_data_json)
                        if request.method == "GET" and parsed.path == path and parse_qs(parsed.query).get("id") == [doc_id]:
                            lookups.append(doc_id)

                    page.on("request", observe)
                    try:
                        view._navigate(page, f"/knowledge/{client.dataset}/documents")

                        def open_dialog() -> None:
                            if wide:
                                page.get_by_role("button", name=re.compile(r"Change the chunk method of chapters\.txt")).click()
                            else:
                                page.get_by_role("button", name="chapters.txt 的更多操作").click()
                                page.get_by_role("menuitem", name="配置解析方式").click()

                        panel = page.locator("#document-parser-draft details")
                        size = panel.get_by_role("spinbutton", name="Recommended chunk size" if wide else "建议文本块大小")
                        save = page.locator('button[type="submit"][form="document-parser-draft"]')
                        open_dialog()
                        if wide:
                            page.route(f"**/api/v1/agents/{pipeline}", lambda route: route.fulfill(status=503, json={"code": 503, "message": "Unavailable"}), times=1)
                        panel.locator("summary").click()
                        if wide:
                            panel.get_by_role("button", name="Retry", exact=True).click()
                        expect(size).to_have_value(str(initial))
                        size.fill(str(target))
                        edit_breaks = panel.locator('button[aria-label$=" TokenChunker"]')
                        edit_breaks.click()
                        operator = page.get_by_role("dialog").last
                        label = "Preferred breaks" if wide else "优先断句位置"
                        breaks = operator.get_by_role("textbox", name=re.compile("^" + label))
                        expect(breaks.first).to_have_value("." if wide else r"\n")
                        if wide:
                            breaks.first.fill(r"\n")
                            add = operator.get_by_role("button", name="Add to Preferred breaks")
                            for index, text in enumerate(["END", "`STOP`"], 1):
                                add.press("Enter")
                                expect(breaks.nth(index)).to_be_focused()
                                breaks.nth(index).fill(text)
                        else:
                            expect(breaks).to_have_count(3)
                            for index in (3, 2, 1):
                                operator.get_by_role("button", name=f"移除{label} {index}").press("Enter")
                            expect(breaks).to_have_count(0)
                            expect(operator).to_contain_text("按内置规则")
                        delimiters = ["\n", "END", "`STOP`"] if wide else []
                        view._screenshot(page, "breaks", theme, viewport, status="Preferred breaks before save")
                        operator.get_by_role("button", name="Confirm" if wide else "确认", exact=True).click()
                        edit_pdf = panel.locator('button[aria-label$=" Parser"]')
                        edit_pdf.click()
                        operator = page.get_by_role("dialog").last
                        first = operator.locator('input[data-pdf-page="from"]')
                        last = operator.locator('input[data-pdf-page="to"]')
                        expect(first).to_have_value("1" if wide else "2")
                        expect(last).to_have_value("100000" if wide else "5")
                        selection = [[2, 5]] if wide else [[1, 3]]
                        first.fill(str(selection[0][0]))
                        last.fill(str(selection[0][1]))
                        operator.get_by_role("button", name="Confirm" if wide else "确认", exact=True).click()
                        expect(edit_pdf).to_be_visible()
                        expect(panel).not_to_contain_text("knowledge.settings.")
                        expect(panel).not_to_contain_text("flow.")
                        size.scroll_into_view_if_needed()
                        view._screenshot(page, "draft", theme, viewport, status="Unsaved document parameters")
                        if wide:
                            page.route("**" + path + "/" + doc_id, lambda route: route.fulfill(status=503, json={"code": 503, "message": "Unavailable"}), times=1)
                            save.click()
                            expect(page.locator("#document-parser-draft [role=alert]").first).to_be_visible()
                            expect(size).to_have_value(str(target))
                            assert client.document(doc_id)["parser_config"]["TokenChunker"]["chunk_token_size"] == initial
                        lookups.clear()
                        with page.expect_response(lambda res: res.request.method == "PATCH" and urlsplit(res.url).path == path + "/" + doc_id) as result:
                            save.click()
                        expected = {"parser_config": {"TokenChunker": {"chunk_token_size": target, "delimiters": delimiters}, "Parser": {"pdf": {"pages": selection}}}}
                        assert sent == [expected] * (2 if wide else 1)
                        saved = response_data(result.value.json(), label="Document PATCH", http_status=result.value.status)
                        expect(save).to_be_hidden()
                        assert lookups == [doc_id]
                        readback = client.document(doc_id)
                        assert saved["parser_config"] == readback["parser_config"]
                        with Session(env["engine"]) as db:
                            doc = db.get_one(Document, doc_id)
                            assert doc.pipeline_id == pipeline and doc.parser_config == readback["parser_config"]
                            assert doc.parser_config["TokenChunker"] == {"chunk_token_size": target, "delimiters": delimiters}
                            assert doc.parser_config["Parser"]["pdf"] == {**graph["components"]["Parser"]["obj"]["params"]["setups"]["pdf"], "pages": selection}
                            assert db.get_one(Knowledgebase, client.dataset).parser_config == dataset_config
                            assert db.get_one(UserCanvas, pipeline).dsl == graph
                        page.reload(wait_until="networkidle")
                        open_dialog()
                        panel.locator("summary").click()
                        expect(size).to_have_value(str(target))
                        edit_breaks.click()
                        expect(operator.get_by_role("button", name="Add to Preferred breaks" if wide else "添加到优先断句位置")).to_be_visible()
                        expect(breaks).to_have_count(len(delimiters))
                        if not wide:
                            expect(operator).to_contain_text("按内置规则")
                        if wide:
                            for index, text in enumerate([r"\n", "END", "`STOP`"]):
                                expect(breaks.nth(index)).to_have_value(text)
                        operator.get_by_role("button", name="Cancel" if wide else "取消", exact=True).click()
                        edit_pdf.click()
                        expect(first).to_have_value(str(selection[0][0]))
                        expect(last).to_have_value(str(selection[0][1]))
                        operator.get_by_role("button", name="Cancel" if wide else "取消", exact=True).click()
                        size.scroll_into_view_if_needed()
                        view._screenshot(page, "reloaded", theme, viewport, status="Saved, reloaded, unchanged canvas")
                        save.click()
                        expect(save).to_be_hidden()
                        assert sent == [expected] * (2 if wide else 1)
                    except Exception:
                        view._screenshot(page, "failure", theme, viewport, status="Failed")
                        raise
        report.completed = True
    finally:
        client.session.close()
        REDIS_CONN.REDIS.delete(replica)
        assert not REDIS_CONN.REDIS.exists(replica)
        report.contact_sheets()
        report.save()
