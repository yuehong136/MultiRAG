"""Exercise template copying against the live tenant model inventory and independent SQL."""

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import sqlalchemy as sa
from playwright.sync_api import Page, expect, sync_playwright
from sqlalchemy.orm import Session

from api.db.db_models import CanvasTemplate, Knowledgebase, TenantModel, TenantModelInstance, TenantModelProvider, UserCanvas, UserCanvasVersion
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
    "Documentation assistant": ("your_starter_dataset_chatbot", "chat", 1),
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
    datasets = {name: uuid4().hex for name in ("Starter material", "Product guide", "Other private files")}
    template_ids = {title: uuid4().hex for title in TEMPLATES}
    catalog: dict[str, dict[str, Any]] = {}
    models: dict[str, str] = {}
    model_names = {"chat": "Reading model", "image2text": "Photo model"}
    owned = sa.and_(UserCanvas.user_id == owner, UserCanvas.title.in_(list(TEMPLATES)))
    providers = sa.select(TenantModelProvider.id).where(TenantModelProvider.tenant_id == owner)
    ResourceJournal("Template model picker").event("reserve-template-copies", tenant=owner, templates=template_ids, datasets=datasets, titles=list(TEMPLATES))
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
            embedding = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="Document vectors", model_types=("embedding",)).id
            for name, dataset_id in datasets.items():
                creator = env["owners"][1] if name == "Other private files" else owner
                db.add(Knowledgebase(id=dataset_id, tenant_id=creator, created_by=creator, name=name, embd_id=embedding, tenant_embd_id=embedding, chunk_num=1, doc_num=1, permission="me"))
            db.commit()
        response = env["client"].get(env["base"] + "/api/v1/agents/templates", timeout=15)
        assert response.status_code == 200 and response.json()["retcode"] == 0
        actual = {row["id"]: row["dsl"] for row in response.json()["data"]}
        assert all(actual[template_ids[title]] == dsl for title, dsl in catalog.items())
        with product_web_server(env["base"], report) as base, sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
            view = WebAcceptance(client, report, base, lambda: None)
            for title, (slug, kind, count) in TEMPLATES.items():
                size = PHONE if kind == "image2text" or title == "Summarize chunks" else DESKTOP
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
                        if title in {"Documentation assistant", "Service routing"}:
                            _bind_sources(view, page, key, env, datasets, embedding, tool=title == "Documentation assistant")
                            with Session(engine) as db:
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
            db.execute(sa.delete(Knowledgebase).where(Knowledgebase.id.in_(list(datasets.values()))))
            db.execute(sa.delete(TenantModel).where(TenantModel.provider_id.in_(providers)))
            db.execute(sa.delete(TenantModelInstance).where(TenantModelInstance.provider_id.in_(providers)))
            db.execute(sa.delete(TenantModelProvider).where(TenantModelProvider.tenant_id == owner))
            db.commit()
        with Session(engine) as db:
            assert not db.scalars(sa.select(UserCanvas.id).where(owned)).all()
            assert not db.scalars(sa.select(CanvasTemplate.id).where(CanvasTemplate.id.in_(list(template_ids.values())))).all()
            assert not db.scalars(providers).all()
            assert not db.scalars(sa.select(Knowledgebase.id).where(Knowledgebase.id.in_(list(datasets.values())))).all()
        client.session.close()
        report.contact_sheets()
        report.save()


def _bind_sources(view: WebAcceptance, page: Page, key: str, env: dict[str, Any], datasets: dict[str, str], embedding: str, *, tool: bool) -> None:
    owner = "Agent:StalePandasDream" if tool else "Retrieval:EightyDaysHappen"
    tool_id = "Retrieval:WarmWeeksRead"
    node = page.locator(f'.react-flow__node[data-id="{owner}"]')
    if tool:
        icon = page.locator(f'.react-flow__node button[data-tool-id="{tool_id}"]')
        expect(page.locator(".react-flow__node").filter(has_text="Documentation search")).to_be_visible()
        icon.click()
    else:
        node.click()
    selector = page.get_by_role("combobox").filter(has_text="Select knowledge bases")
    selector.click()
    choices = page.get_by_role("dialog", name="Knowledge base", exact=True)
    first = choices.get_by_role("option").filter(has_text="Starter material")
    second = choices.get_by_role("option").filter(has_text="Product guide")
    expect(first).to_be_visible()
    expect(choices.get_by_text("Other private files")).to_have_count(0)
    first.click()
    second.click()
    first.click()
    choices.get_by_role("button", name="Clear", exact=True).click()
    expect(selector).to_be_visible()
    second.click()
    choices.get_by_role("button", name="Close", exact=True).click()
    chosen = page.get_by_role("combobox").filter(has_text="Product guide")
    expect(chosen).to_be_visible()
    view._screenshot(page, "tool-source" if tool else "node-source", "light", DESKTOP, status="Selected a dataset in the copied agent")
    with page.expect_response(lambda r: r.request.method == "PUT" and urlsplit(r.url).path == f"/api/v1/agents/{key}") as saved:
        page.get_by_role("button", name="Save", exact=True).click()
    response = saved.value.json()
    assert response["retcode"] == 0
    data = env["client"].get(f"{env['base']}/api/v1/agents/{key}", timeout=15).json()
    assert data["retcode"] == 0
    dsl = data["data"]["dsl"]
    with Session(env["engine"]) as db:
        row = db.get(UserCanvas, key)
        assert row is not None and row.dsl == dsl and row.update_time == response["data"]["update_time"]
        assert db.scalar(sa.select(UserCanvasVersion.id).where(UserCanvasVersion.user_canvas_id == key)) is not None
    runtime = dsl["components"][owner]["obj"]["params"]
    editor = next(n["data"]["form"] for n in dsl["graph"]["nodes"] if n["id"] == owner)
    for form in [editor, runtime]:
        if tool:
            assert [item["id"] for item in form["tools"]] == [tool_id]
            form = form["tools"][0]["params"]
        assert form["retrieval_from"] == "dataset" and "kb_ids" not in form
        assert form["dataset_ids"] == [datasets["Product guide"]]
    page.reload()
    node.click()
    if tool:
        expect(page.locator(".react-flow__node").filter(has_text="Documentation search")).to_be_visible()
        page.locator(f'li button[data-tool-id="{tool_id}"]').click()
    expect(chosen).to_be_visible()
    view._screenshot(page, "tool-reopened" if tool else "node-reopened", "light", DESKTOP, status="Verified the persisted dataset after reopening")
    _first_retrieval(dsl, env["owners"][0], owner, tool_id if tool else None, embedding, datasets["Product guide"])


def _first_retrieval(dsl: dict[str, Any], tenant: str, owner: str, tool_id: str | None, embedding: str, dataset: str) -> None:
    from agent.canvas import Canvas
    from agent.tools import retrieval
    from agent.tools.retrieval import Retrieval, RetrievalParam

    query = "Show my guide"
    calls = []

    async def vectors(tenant_id: str, model_id: str, *, model_type: str) -> object:
        assert (tenant_id, model_id, model_type) == (tenant, embedding, "embedding")
        return object()

    async def fetch(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args[0], args[3], kwargs["kb_ids"]))
        return {"chunks": [], "doc_aggs": []}

    canvas = Canvas(json.dumps(dsl), tenant_id=tenant, task_id=uuid4().hex)
    try:
        if tool_id:
            params = RetrievalParam()
            params.update(dsl["components"][owner]["obj"]["params"]["tools"][0]["params"])
            operation = Retrieval(canvas, tool_id, params)
        else:
            operation = canvas.get_component_obj(owner)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(retrieval, "build_bundle_by_id_async", vectors)
            patch.setattr(operation, "_rank_feature", lambda *_: {})
            patch.setitem(vars(retrieval.settings), "retriever", SimpleNamespace(retrieval=fetch, retrieval_by_children=lambda chunks, _: chunks))
            asyncio.run(operation._invoke_async(query=query))
        assert calls == [(query, [tenant], [dataset])]
    finally:
        canvas._thread_pool.shutdown(wait=True)
