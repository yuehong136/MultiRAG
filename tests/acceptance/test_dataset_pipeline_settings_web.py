"""Edit a dataset-specific pipeline on the real settings page and read SQL independently."""

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import sqlalchemy as sa
from playwright.sync_api import expect, sync_playwright
from sqlalchemy.orm import Session, sessionmaker

from api import apps
from api.apps.services.canvas_replica_service import CanvasReplicaService
from api.db import db_models
from api.db.db_models import LLM, Knowledgebase, LLMFactories, TenantModel, TenantModelInstance, TenantModelProvider, UserCanvas
from core.utils.redis_conn import REDIS_CONN
from scripts.acceptance.api import ProductAPI, response_data
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.dataset_management_http import management_api as management_api
from tests.support.product_acceptance import product_web_server
from tests.support.registered_model import register_model


@pytest.mark.parametrize("imported", [False, True], ids=["template", "imported"])
def test_dataset_pipeline_settings_round_trip(management_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, imported: bool) -> None:
    env = management_api
    engine = env["engine"]
    tenant = env["users"][0]
    dataset = env["datasets"][0]
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(apps, "SessionLocal", factory)
    monkeypatch.setattr(db_models, "SessionLocal", factory)
    template = Path(__file__).parents[2] / "agent/templates/ingestion_pipeline_general.json"
    dsl = json.loads(template.read_text())["dsl"]
    extractor = next(key for key in dsl["components"] if key.startswith("Extractor:"))
    parser = next(key for key in dsl["components"] if key.startswith("Parser:"))
    if imported:
        # Update references in the execution graph and the editor's copy together.
        dsl = json.loads(json.dumps(dsl).replace(extractor, "enrich").replace(parser, "read"))
        extractor, parser = "enrich", "read"
    canvas_id = uuid4().hex
    model = "pipeline-" + uuid4().hex
    replica = CanvasReplicaService._replica_key(canvas_id, tenant, tenant)
    assert not REDIS_CONN.REDIS.exists(replica)
    directory = "dataset-pipeline-imported" if imported else "dataset-pipeline-web"
    report = Evidence(Path(env["record_path"]).parent / directory, mode="full")
    report.metadata.update(embedding="Registered fixture only", limits=["Real Web, HTTP and PostgreSQL. This test does not run inference."], canvas_id=canvas_id)
    report.save()
    client = ProductAPI(env["base"], env["jwt"][0], dataset)
    report.secrets.append(client.token)
    with Session(engine) as db:
        created = db.get(LLMFactories, "Builtin") is None
        if created:
            db.add(LLMFactories(name="Builtin", tags="Text Embedding", status="1"))
        db.add(LLM(fid="Builtin", llm_name=model, mdl_type="embedding", max_tokens=8192, tags="Text Embedding", status="1"))
        registered = register_model(db, tenant_id=tenant, provider_name="Builtin", model_name=model, model_types=("embedding",))
        model_id = registered.id
        sources = [(TenantModel, model_id), (TenantModelInstance, registered.instance_id), (TenantModelProvider, registered.provider_id), (UserCanvas, canvas_id)]
        db.add(UserCanvas(id=canvas_id, user_id=tenant, canvas_category="dataflow_canvas", title="Pipeline settings", dsl=dsl))
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(embd_id=model_id, tenant_embd_id=model_id))
        db.commit()
    try:
        initial = client.request("PUT", client.path, json={"pipeline_id": canvas_id, "parser_config": {extractor: {"auto_questions": 4}, parser: {"pdf": {"remove_toc": False}}}})
        assert initial["parser_config"][extractor]["auto_questions"] == 4
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            for theme, locale, summary, count, question_label, toc_label in [
                ("light", "en-US", "Pipeline parameters", 0, "Auto question extraction", "PDF · Remove table of contents"),
                ("dark", "zh-CN", "数据管道参数", 3, "自动问题提取", "PDF · 去除目录"),
            ]:
                errors: list[str] = []
                with view._context(browser, theme, (1440, 1000), errors) as context:
                    context.add_init_script(f"localStorage.setItem('i18n_language', '{locale}');")
                    context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                    page = context.new_page()
                    view._observe(page, errors, [])
                    view._navigate(page, f"/knowledge/{dataset}/settings")
                    assert client.request("GET", client.path).get("pipeline_id") == canvas_id
                    expect(page.locator("body")).to_contain_text(summary, timeout=20000)
                    panel = page.locator("details").filter(has=page.locator("summary", has_text=summary))
                    if imported:
                        # The lookup can fail independently of the dataset. Retry against the real service.
                        page.route(f"**/api/v1/agents/{canvas_id}", lambda route: route.fulfill(status=503, json={"code": 503, "message": "Unavailable"}), times=1)
                    panel.locator("summary").click()
                    if imported:
                        retry = panel.get_by_role("button", name="Retry" if locale == "en-US" else "重试", exact=True)
                        expect(retry).to_be_visible(timeout=15000)
                        retry.click()
                    number = panel.get_by_role("spinbutton", name=question_label)
                    flag = panel.get_by_role("switch", name=toc_label)
                    expect(number).to_have_value("4" if not count else "0")
                    expect(panel).not_to_contain_text("flow.")
                    if imported:
                        page.set_viewport_size({"width": 520, "height": 900})
                    number.fill("2")
                    number.press("Tab")
                    edit = panel.locator(f'button[aria-label$=" {extractor}"]')
                    dialog = page.get_by_role("dialog")
                    questions = dialog.locator('input[name="auto_questions"]')
                    edit.click()
                    expect(questions).to_have_value("2", timeout=15000)
                    questions.fill("7")
                    dialog.get_by_role("button", name="Cancel" if locale == "en-US" else "取消", exact=True).click()
                    expect(dialog).to_be_hidden()
                    expect(number).to_have_value("2")
                    edit.click()
                    expect(questions).to_have_value("2")
                    expect(dialog).to_contain_text("Questions per chunk" if locale == "en-US" else "每块问题数")
                    expect(dialog).not_to_contain_text("flow.")
                    questions.fill(str(count))
                    expect(dialog).to_be_in_viewport()
                    view._screenshot(page, "pipeline-operator", theme, (520, 900) if imported else (1440, 1000), status=locale + " unsaved extractor draft")
                    dialog.get_by_role("button", name="Confirm" if locale == "en-US" else "确认", exact=True).click()
                    expect(dialog).to_be_hidden()
                    expect(number).to_have_value(str(count))
                    parser_edit = panel.locator(f'button[aria-label$=" {parser}"]')
                    parser_edit.click()
                    ranges = dialog.locator("input[data-pdf-page]")
                    submit = dialog.get_by_role("button", name="Confirm" if locale == "en-US" else "确认", exact=True)
                    start = dialog.locator('input[data-pdf-page="from"]')
                    end = dialog.locator('input[data-pdf-page="to"]')
                    if locale == "en-US":
                        expect(end.first).to_have_value("100000")
                        end.first.fill("2")
                        dialog.get_by_role("button", name="Add page range", exact=True).click()
                        start.nth(1).fill("4")
                        end.nth(1).fill("3")
                        submit.click()
                        expect(dialog).to_be_visible()
                        expect(dialog).to_contain_text("Enter positive whole numbers")
                        end.nth(1).fill("4")
                        selection = [[1, 2], [4, 4]]
                    else:
                        expect(start.nth(1)).to_have_value("4")
                        dialog.get_by_role("button", name="移除页码范围 2", exact=True).click()
                        dialog.get_by_role("button", name="移除页码范围 1", exact=True).click()
                        expect(ranges).to_have_count(0)
                        selection = []
                    dialog.get_by_role("button", name="Add page range" if locale == "en-US" else "添加页码范围", exact=True).scroll_into_view_if_needed()
                    view._screenshot(page, "pipeline-pages", theme, (520, 900) if imported else (1440, 1000), status=locale + " PDF selection")
                    submit.click()
                    expect(dialog).to_be_hidden()
                    if imported:
                        page.set_viewport_size({"width": 1440, "height": 1000})
                    flag.click()
                    with page.expect_response(lambda reply: reply.request.method == "PUT" and urlsplit(reply.url).path == f"/api/v1/datasets/{dataset}") as saved:
                        page.locator('button[type="submit"][form="kb-settings-form"]').click()
                    patch = saved.value.request.post_data_json["parser_config"]
                    assert patch == {extractor: {"auto_questions": count}, parser: {"pdf": {"remove_toc": count == 0, "pages": selection}}}
                    # Saving unrelated parameters must not re-bind an unchanged embedding model.
                    assert "embedding_model" not in saved.value.request.post_data_json
                    assert saved.value.ok, saved.value.json()
                    result = response_data(saved.value.json(), label="Pipeline settings save", http_status=saved.value.status)
                    with Session(engine) as db:
                        row = db.get(Knowledgebase, dataset)
                        assert row.pipeline_id == canvas_id and row.parser_config == result["parser_config"]
                        assert row.embd_id == row.tenant_embd_id == model_id
                        assert row.parser_config[extractor]["auto_questions"] == count
                        assert row.parser_config[parser]["pdf"] == {**initial["parser_config"][parser]["pdf"], "remove_toc": count == 0, "pages": selection}
                        assert db.get(UserCanvas, canvas_id).dsl == dsl
                    page.reload(wait_until="networkidle")
                    panel.locator("summary").click()
                    expect(number).to_have_value(str(count))
                    expect(flag).to_have_attribute("aria-checked", "true" if not count else "false")
                    parser_edit.click()
                    expect(dialog).to_be_visible()
                    expect(ranges).to_have_count(len(selection) * 2)
                    assert ranges.evaluate_all("inputs=>inputs.map(input=>Number(input.value))") == [n for pair in selection for n in pair]
                    dialog.get_by_role("button", name="Cancel" if locale == "en-US" else "取消", exact=True).click()
                    number.scroll_into_view_if_needed()
                    view._screenshot(page, "pipeline-parameters", theme, (1440, 1000), status=locale + " saved and reloaded")
                    assert not errors, errors
        report.contact_sheets()
        report.completed = True
        report.save()
    finally:
        client.session.close()
        REDIS_CONN.REDIS.delete(replica)
        assert not REDIS_CONN.REDIS.exists(replica)
        with engine.begin() as db:
            db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(tenant_embd_id=None, pipeline_id=None))
            for table, identifier in sources:
                db.execute(sa.delete(table).where(table.id == identifier))
            db.execute(sa.delete(LLM).where(LLM.llm_name == model))
            if created:
                db.execute(sa.delete(LLMFactories).where(LLMFactories.name == "Builtin"))
        with engine.connect() as db:
            assert all(not db.scalar(sa.select(sa.func.count()).select_from(table).where(table.id == identifier)) for table, identifier in sources)
            assert not db.scalar(sa.select(sa.func.count()).select_from(LLM).where(LLM.llm_name == model))
