"""Exercise template copying against the live tenant model inventory and independent SQL."""

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import sqlalchemy as sa
from playwright.sync_api import Page, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db.db_models import CanvasTemplate, TenantModel, TenantModelInstance, TenantModelProvider, UserCanvas, UserCanvasVersion
from scripts.acceptance.api import ProductAPI
from scripts.acceptance.browser import WebAcceptance
from scripts.acceptance.evidence import Evidence
from tests.support.agent_tags import tags_http_api
from tests.support.database import scratch_database
from tests.support.product_acceptance import product_web_server
from tests.support.registered_model import register_model
from tests.support.resource_journal import ResourceJournal

DESKTOP = (1440, 960)
PHONE = (390, 844)
TEMPLATES = {
    "Service routing": ("smart_customer_service_specialist", "chat", 4),
    "Equity research": ("stock_market_research_assistant", "chat", 4),
    "Photo translator": ("photo_text_translator", "image2text", 1),
    "Summarize chunks": ("chunk_summary", "chat", 1),
    "Four extractors": ("advanced_ingestion_pipeline", "chat", 4),
    "Read documents": ("ingestion_pipeline_general", "", 0),
}


def _slots(dsl: dict[str, Any]) -> dict[str, str]:
    selected: dict[str, str] = {}

    def inspect(key: str, label: str, form: dict[str, Any]) -> None:
        if label in {"Agent", "Categorize"} or (label == "Extractor" and form.get("field_name")):
            selected[key] = form["llm_id"]
        for tool in form.get("tools", []):
            inspect(tool.get("id", ""), tool["component_name"], tool["params"])

    for key, row in dsl["components"].items():
        inspect(key, row["obj"]["component_name"], row["obj"]["params"])
    for node in dsl["graph"]["nodes"]:
        data = node["data"]
        if node["id"] in selected:
            assert data["form"]["llm_id"] == selected[node["id"]]
    return selected


def _copy(view: WebAcceptance, page: Page, size: tuple[int, int], title: str, kind: str, model_name: str, posts: list[dict[str, Any]]) -> str:
    before = len(posts)
    view._navigate(page, "/agent-templates")
    page.get_by_role("button", name=title, exact=True).press("Enter")
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    field = dialog.locator("#template-name")
    expect(field).to_have_value(title)
    submit = dialog.get_by_role("button", name="Create from template", exact=True)
    if kind:
        label = "Vision model" if kind == "image2text" else "Chat model"
        trigger = dialog.get_by_role("combobox", name=label, exact=True)
        expect(submit).to_be_disabled()
        field.press("Enter")
        expect(dialog).to_be_visible()
        assert len(posts) == before
        expect(trigger).to_be_enabled()
        trigger.press("ArrowDown")
        expect(trigger).to_have_attribute("aria-expanded", "true")
        choice = page.get_by_role("option").filter(has_text=model_name)
        expect(choice).to_have_count(1)
        expect(page.get_by_role("option").filter(has_text="Unavailable reader")).to_have_count(0)
        page.keyboard.press("Enter")
        expect(trigger).to_contain_text(model_name)
        expect(submit).to_be_enabled()
    else:
        expect(dialog.get_by_role("combobox", name="Chat model", exact=True)).to_have_count(0)
        expect(submit).to_be_enabled()
    assert page.evaluate("document.documentElement.scrollWidth<=window.innerWidth")
    view._screenshot(page, title.replace(" ", "-"), "light", size, status="Create an independent copy of " + title)
    with page.expect_response(lambda r: r.request.method == "POST" and urlsplit(r.url).path == "/api/v1/agents") as response:
        submit.press("Enter")
    result = response.value.json()
    assert result["retcode"] == 0 and len(posts) == before + 1
    key = result["data"]["id"]
    page.wait_for_url("**/agent/" + key + "**", timeout=20000)
    return key


def test_model_choice_when_copying_templates(tmp_path: Path) -> None:
    evidence = Path(os.environ.get("AGENT_RELEASE_EVIDENCE", tmp_path)) / "template-models"
    with scratch_database(tmp_path) as engine, tags_http_api(engine, evidence) as env:
        _run(env, evidence)


def _run(env: dict[str, Any], evidence: Path) -> None:
    owner = env["owners"][0]
    report = Evidence(evidence, mode="full")
    report.secrets.extend(env["jwts"])
    report.save()
    engine = env["engine"]
    client = ProductAPI(env["base"], env["jwts"][0], owner)
    errors: list[str] = []
    posts: list[dict[str, Any]] = []
    template_ids = {title: uuid4().hex for title in TEMPLATES}
    catalog: dict[str, dict[str, Any]] = {}
    models: dict[str, str] = {}
    model_names = {"chat": "Reading model", "image2text": "Photo model"}
    owned = sa.and_(UserCanvas.user_id == owner, UserCanvas.title.in_(list(TEMPLATES)))
    providers = sa.select(TenantModelProvider.id).where(TenantModelProvider.tenant_id == owner)
    ResourceJournal("Template model picker").event("reserve-template-copies", tenant=owner, templates=template_ids, titles=list(TEMPLATES))
    try:
        with Session(engine) as db:
            for title, (slug, _, _) in TEMPLATES.items():
                original = json.loads((Path("agent/templates") / (slug + ".json")).read_text(encoding="utf-8"))
                catalog[title] = original["dsl"]
                db.add(
                    CanvasTemplate(
                        id=template_ids[title],
                        title={"en": title},
                        description={"en": "Organize your reading notes"},
                        canvas_category=original.get("canvas_category", "agent_canvas"),
                        canvas_type=original.get("canvas_type"),
                        dsl=original["dsl"],
                    )
                )
            for kind, model_name in model_names.items():
                row = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name=model_name, model_types=(kind,), is_tools=True)
                models[kind] = row.id
            register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="Unavailable reader", model_types=("chat",), is_tools=True, status="inactive")
            db.commit()
        response = env["client"].get(env["base"] + "/api/v1/agents/templates", timeout=15)
        assert response.status_code == 200 and response.json()["retcode"] == 0
        actual = {row["id"]: row["dsl"] for row in response.json()["data"]}
        assert all(actual[template_ids[title]] == dsl for title, dsl in catalog.items())
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            for title, (slug, kind, count) in TEMPLATES.items():
                size = PHONE if kind == "image2text" or count == 1 else DESKTOP
                with view._context(browser, "light", size, errors) as context:
                    context.add_init_script("localStorage.setItem('i18n_language','en-US')")
                    page = context.new_page()
                    view._observe(page, errors, [])
                    page.on("request", lambda req: posts.append(req.post_data_json) if req.method == "POST" and urlsplit(req.url).path == "/api/v1/agents" else None)
                    try:
                        key = _copy(view, page, size, title, kind, model_names.get(kind, ""), posts)
                        saved = env["client"].get(f"{env['base']}/api/v1/agents/{key}", timeout=15).json()
                        assert saved["retcode"] == 0
                        with Session(engine) as db:
                            copy = db.get(UserCanvas, key)
                            assert copy is not None and copy.user_id == owner
                            expected = "dataflow_canvas" if "Extractor" in json.dumps(catalog[title]) else "agent_canvas"
                            assert copy.canvas_category == expected
                            submit = posts[-1]["dsl"]
                            for payload in [json.loads(submit) if isinstance(submit, str) else submit, copy.dsl, saved["data"]["dsl"]]:
                                slots = _slots(payload)
                                assert len(slots) == count
                                assert not slots or set(slots.values()) == {models[kind]}
                            assert db.get(CanvasTemplate, template_ids[title]).dsl == catalog[title]
                    except Exception:
                        view._screenshot(page, "unexpected-" + slug, "light", size, status="Template copy interrupted")
                        raise
        assert not errors, errors
        assert len(posts) == len(TEMPLATES)
        report.completed = True
    finally:
        with Session(engine) as db:
            keys = list(db.scalars(sa.select(UserCanvas.id).where(owned)))
            db.execute(sa.delete(UserCanvasVersion).where(UserCanvasVersion.user_canvas_id.in_(keys)))
            db.execute(sa.delete(UserCanvas).where(owned))
            db.execute(sa.delete(CanvasTemplate).where(CanvasTemplate.id.in_(list(template_ids.values()))))
            db.execute(sa.delete(TenantModel).where(TenantModel.provider_id.in_(providers)))
            db.execute(sa.delete(TenantModelInstance).where(TenantModelInstance.provider_id.in_(providers)))
            db.execute(sa.delete(TenantModelProvider).where(TenantModelProvider.tenant_id == owner))
            db.commit()
        with Session(engine) as db:
            assert not db.scalars(sa.select(UserCanvas.id).where(owned)).all()
            assert not db.scalars(sa.select(CanvasTemplate.id).where(CanvasTemplate.id.in_(list(template_ids.values())))).all()
            assert not db.scalars(providers).all()
        client.session.close()
        report.contact_sheets()
        report.save()
