"""Create and rebind a dataset through the actual Web client, then inspect the uploaded snapshots."""

import json
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import sqlalchemy as sa
from playwright.sync_api import Page, expect, sync_playwright
from sqlalchemy.orm import Session, sessionmaker

from api import apps
from api.apps.services.canvas_replica_service import CanvasReplicaService
from api.db import db_models
from api.db.db_models import LLM, Document, File, File2Document, Knowledgebase, LLMFactories, Tenant, TenantModel, TenantModelInstance, TenantModelProvider, UserCanvas
from api.db.services.knowledgebase_service import KnowledgebaseService
from core.utils.redis_conn import REDIS_CONN
from scripts.acceptance.api import SOURCE, ProductAPI, response_data
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.product_acceptance import product_web_server
from tests.support.registered_model import register_model
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api


def _choose(page: Page, title: str) -> None:
    selector = page.get_by_role("combobox", name="Search pipelines", exact=True)
    selector.focus()
    selector.press("ArrowDown")
    page.get_by_role("option", name=title, exact=True).click()
    expect(selector).to_have_value(title)


def _create(page: Page, view: WebAcceptance, engine: sa.Engine, owner: str, model: str, pipeline: str, errors: list[str]) -> str:
    view._navigate(page, "/knowledge/create")
    name = page.locator('input[id$="-name"]')
    description = page.locator('textarea[id$="-description"]')
    submit = page.locator('form button[type="submit"]')
    name.fill("Field reports")
    description.fill("December observations")
    page.get_by_role("radio", name="Data pipeline", exact=True).click()
    expect(submit).to_be_disabled()
    _choose(page, "First pipeline")
    # Insert a competing row after the real availability read. The browser
    # exercises a unique-index failure, then the normal numbered-name path.
    available = KnowledgebaseService.available_name

    def insert_concurrent(db: Session, *, tenant_id: str, name: str) -> str:
        selected = available(db, tenant_id=tenant_id, name=name)
        assert selected == name == "Race reports" and tenant_id == owner
        with Session(engine) as other:
            other.add(Knowledgebase(id=uuid4().hex, tenant_id=owner, created_by=owner, name=selected, embd_id=model))
            other.commit()
        return selected

    with pytest.MonkeyPatch.context() as racing:
        racing.setattr(KnowledgebaseService, "available_name", staticmethod(insert_concurrent))
        duplicate = "Race reports"
        name.fill(duplicate)
        with page.expect_response(lambda reply: reply.request.method == "POST" and urlsplit(reply.url).path == "/api/v1/datasets") as rejected:
            submit.click()
        response = rejected.value
        assert response.status == 200
        assert response.json()["code"] == 102 and response.json()["message"] == f"Dataset name '{duplicate}' already exists"
        # The transport records nonzero responses. Account for only this
        # deliberate rejection, leaving every unexpected browser error fatal.
        assert errors == ["Business error [102]: /api/v1/datasets"], errors
        errors.pop()
        expect(name).to_be_focused()
        expect(name).to_have_attribute("aria-invalid", "true")
        expect(page.locator('form [role="alert"]')).to_contain_text("already exists")
        expect(description).to_have_value("December observations")
        expect(page.get_by_role("combobox", name="Search pipelines", exact=True)).to_have_value("First pipeline")
        expect(submit).to_be_disabled()
        with Session(engine) as db:
            assert sorted(db.scalars(sa.select(Knowledgebase.name).where(Knowledgebase.tenant_id == owner))) == ["Field reports", "Race reports"]
    view._screenshot(page, "duplicate", "light", (1400, 960), status="Concurrent name conflict, draft preserved")
    name.fill("FIELD REPORTS")
    with page.expect_response(lambda reply: reply.request.method == "POST" and urlsplit(reply.url).path == "/api/v1/datasets") as created:
        submit.click()
    response = created.value
    command = response.request.post_data_json
    assert command["pipeline_id"] == pipeline and command["parse_type"] == 2 and command["embedding_model"] == model
    assert not (set(command) & {"chunk_method", "parser_id", "ext"})
    result = response_data(response.json(), label="Create pipeline dataset", http_status=response.status)
    assert result["name"] == "FIELD REPORTS(1)"
    dataset = result["id"]
    assert result["pipeline_id"] == pipeline
    page.wait_for_url(f"**/knowledge/{dataset}/**", wait_until="networkidle")
    return dataset


def _switch(page: Page, view: WebAcceptance, dataset: str, pipeline: str) -> None:
    view._navigate(page, f"/knowledge/{dataset}/settings")
    panel = page.locator("details").filter(has=page.locator("summary", has_text="Pipeline parameters"))
    count = panel.get_by_role("spinbutton", name="Auto question extraction")
    for title, expected in [(None, "4"), ("Second pipeline", "2"), ("First pipeline", "4"), ("Second pipeline", "2")]:
        if title:
            _choose(page, title)
        panel.locator("summary").click()
        expect(count).to_have_value(expected)
        count.fill("7")
    count.fill("0")
    with page.expect_response(lambda reply: reply.request.method == "PUT" and urlsplit(reply.url).path == f"/api/v1/datasets/{dataset}") as saved:
        page.locator('button[type="submit"][form="kb-settings-form"]').click()
    response = saved.value
    command = response.request.post_data_json
    assert command["pipeline_id"] == pipeline and "ext" not in command
    result = response_data(response.json(), label="Switch dataset pipeline", http_status=response.status)
    assert result["pipeline_id"] == pipeline
    page.reload(wait_until="networkidle")
    panel.locator("summary").click()
    expect(count).to_have_value("0")
    count.scroll_into_view_if_needed()
    view._screenshot(page, "switched", "light", (1400, 960), status="Saved second pipeline and reloaded")


def test_create_dataset_with_pipeline_and_retry(runtime_upload_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = runtime_upload_api
    engine = env["engine"]
    owner = env["owners"][0]
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(apps, "SessionLocal", factory)
    monkeypatch.setattr(db_models, "SessionLocal", factory)
    first, second = uuid4().hex, uuid4().hex
    replicas = [CanvasReplicaService._replica_key(key, owner, owner) for key in (first, second)]
    assert not REDIS_CONN.REDIS.exists(*replicas)
    template = Path(__file__).parents[2] / "agent/templates/ingestion_pipeline_general.json"
    base_dsl = json.loads(template.read_text())["dsl"]
    extractor = next(key for key in base_dsl["components"] if key.startswith("Extractor:"))
    second_dsl = deepcopy(base_dsl)
    second_dsl["components"][extractor]["obj"]["params"]["auto_questions"] = 2
    report = Evidence(Path(env["record_path"]).parent / "create-pipeline", mode="full")
    report.metadata.update(embedding="Registered fixture. No inference.", limits=["Two uploads through the HTTP API without scheduling parsing."], pipelines=[first, second])
    report.secrets.append(env["jwt"])
    report.save()
    model = "embedding-" + uuid4().hex
    env["journal"].event("reserve-create-pipeline", tenant_id=owner, canvases=[first, second], embedding=model, replicas=replicas)
    with Session(engine) as db:
        created = db.get(LLMFactories, "Builtin") is None
        if created:
            db.add(LLMFactories(name="Builtin", tags="Text Embedding", status="1"))
        db.add(LLM(fid="Builtin", llm_name=model, mdl_type="embedding", max_tokens=8192, tags="Text Embedding", status="1"))
        registration = register_model(db, tenant_id=owner, provider_name="Builtin", model_name=model, model_types=("embedding",))
        model_id = registration.id
        sources = [(TenantModel, model_id), (TenantModelInstance, registration.instance_id), (TenantModelProvider, registration.provider_id)]
        db.execute(sa.update(Tenant).where(Tenant.id == owner).values(tenant_embd_id=model_id, embd_id=model_id))
        db.add_all(
            [
                UserCanvas(id=key, user_id=owner, canvas_category="dataflow_canvas", title=title, dsl=dsl)
                for key, title, dsl in [(first, "First pipeline", base_dsl), (second, "Second pipeline", second_dsl)]
            ]
        )
        db.commit()
    client = ProductAPI(env["base"], env["jwt"], first)
    try:
        baseline = client.request("POST", "/datasets", json={"name": "Field reports", "chunk_method": "naive", "embedding_model": model_id})
        client.dataset = baseline["id"]
        assert client.request("GET", client.path)["chunk_method"] == "naive"
        with product_web_server(env["base"], report) as web, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            errors: list[str] = []
            view = WebAcceptance(client, report, web, lambda: None)
            with view._context(browser, "light", (1400, 960), errors) as context:
                context.add_init_script("localStorage.setItem('i18n_language', 'en-US');")
                context.route("https://fonts.googleapis.com/**", lambda route: route.fulfill(status=200, content_type="text/css", body=""))
                page = context.new_page()
                view._observe(page, errors, [])
                client.dataset = _create(page, view, engine, owner, model_id, first, errors)
                assert client.request("GET", client.path)["pipeline_id"] == first
                client.request("PUT", client.path, json={"parser_config": {extractor: {"auto_questions": 4}}})
                before = client.upload("before.txt")
                _switch(page, view, client.dataset, second)
                after = client.upload("after.txt")
                saved = client.request("GET", client.path)
                with Session(engine) as db:
                    kb = db.get(Knowledgebase, client.dataset)
                    assert kb.pipeline_id == saved["pipeline_id"] == second and kb.parser_config == saved["parser_config"]
                    assert kb.name == saved["name"] == "FIELD REPORTS(1)" and kb.description == "December observations"
                    for doc, key, count in [(before, first, 4), (after, second, 0)]:
                        row = db.get(Document, doc)
                        assert row.kb_id == kb.id and row.pipeline_id == key and row.parser_config[extractor]["auto_questions"] == count
                        assert env["storage_adapter"].get(kb.id, row.location) == SOURCE
                    assert db.get(UserCanvas, first).dsl == base_dsl
                    assert db.get(UserCanvas, second).dsl == second_dsl
                report.metadata.update(dataset=client.dataset, concurrent_rejections=1, numbered_names=1, snapshots={before: [first, 4], after: [second, 0]})
        report.contact_sheets()
        report.completed = True
        report.save()
    finally:
        client.session.close()
        REDIS_CONN.REDIS.delete(*replicas)
        assert not REDIS_CONN.REDIS.exists(*replicas)
        with engine.begin() as db:
            datasets = list(db.scalars(sa.select(Knowledgebase.id).where(Knowledgebase.tenant_id == owner)))
            documents = list(db.scalars(sa.select(Document.id).where(Document.kb_id.in_(datasets))))
            db.execute(sa.delete(File2Document).where(File2Document.document_id.in_(documents)))
            db.execute(sa.delete(Document).where(Document.id.in_(documents)))
            db.execute(sa.delete(File).where(File.tenant_id == owner))
            db.execute(sa.delete(Knowledgebase).where(Knowledgebase.id.in_(datasets)))
            db.execute(sa.delete(UserCanvas).where(UserCanvas.id.in_([first, second])))
            db.execute(sa.update(Tenant).where(Tenant.id == owner).values(tenant_embd_id=None, embd_id=""))
            for table, identifier in sources:
                db.execute(sa.delete(table).where(table.id == identifier))
            db.execute(sa.delete(LLM).where(LLM.llm_name == model))
            if created:
                db.execute(sa.delete(LLMFactories).where(LLMFactories.name == "Builtin"))
        with engine.connect() as db:
            assert not db.scalar(sa.select(File2Document.id).where(File2Document.document_id.in_(documents)))
            assert not db.scalar(sa.select(Document.id).where(Document.id.in_(documents)))
            assert not db.scalar(sa.select(File.id).where(File.tenant_id == owner))
            assert not db.scalar(sa.select(Knowledgebase.id).where(Knowledgebase.tenant_id == owner))
            assert not db.scalar(sa.select(UserCanvas.id).where(UserCanvas.id.in_([first, second])))
            assert all(not db.scalar(sa.select(table.id).where(table.id == identifier)) for table, identifier in sources)
        env["journal"].event("create-pipeline-readback", datasets_removed=datasets, documents_removed=documents, redis_absent=True)
