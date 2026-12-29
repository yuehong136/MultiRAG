"""Fixed personal guidance over real published manifests, native chunks and web sessions."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, Document, async_db_connection
from api.db.services.compilation_service import document_mark
from api.db.services.studio_store import Actor
from api.skills import resolve
from api.skills.schemas import SkillError
from api.skills.usage import Json, Use
from common import settings
from common.app_config import get_app_config
from common.constants import TaskStatus
from tests.support.dataset_search_http import search_api as search_api
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api

pytestmark = pytest.mark.integration


class Workshop:
    def __init__(self, env: Json, patch: pytest.MonkeyPatch) -> None:
        self.env = env
        self.kb = env["dataset"]
        self.owner = env["owners"][0]
        self.doc = env["doc"]
        self.chunk = env["rows"]["dataset"][1]["id"]
        self.node = uuid4().hex[:16]
        self.root = uuid4().hex[:16]
        self.path = f"/datasets/{self.kb}/compiled-methods/{self.node}"
        self.sources = self.path + "/sources/" + self.doc
        flags = get_app_config().skill_use
        for flag in ("discovery", "activation", "knowledge", "suggest"):
            patch.setattr(flags, flag, frozenset(env["owners"]))
        self.source_text = "片名最多六个字。片名应提到星仪或风。请把项目代号留在本地。"
        self.change(self.source_text)
        with Session(env["engine"]) as db:
            doc = db.get(Document, self.doc)
            assert doc
            doc.name = "《岚》标题规范.txt"
            doc.run = TaskStatus.DONE.value
            db.flush()
            name = "lan-title"
            self.base = {"doc_id": self.kb, "kb_id": self.kb}
            self.content = {
                "id": self.node,
                **self.base,
                "compile_kwd": "skill",
                "skill_kwd": name,
                "md_with_weight": "## 岚的片名规范",
                "children_kwd": [],
                "depth_int": 0,
                "source_doc_ids": [doc.id],
            }
            self.tree = {
                "id": self.root,
                **self.base,
                "compile_kwd": "skill_all",
                "skill_with_weight": '[{"skill_kwd":"lan-title","md_with_weight":"片名与星仪","children_kwd":[]}]',
                "method_generation": {"build": uuid4().hex, "documents": {doc.id: document_mark(doc)}},
                "input_document_ids": [doc.id],
            }
            for data in (self.content, self.tree):
                db.add(CompilationRow(tenant_id=self.owner, kb_id=self.kb, id=data["id"], domain="skill", doc_id=self.kb, kind=data["compile_kwd"], payload=data))
            db.commit()

    def change(self, text: str) -> None:
        row = {**self.env["rows"]["dataset"][1], "content_with_weight": text}
        collection = self.env["collections"]["dataset"]
        assert settings.docStoreConn.insert([row], collection, self.kb) == []
        self.env["reader"].flush(collection, timeout=60)

    def call(self, path: str, body: Json | None = None, expect: int = 200, *, token: str | None = None) -> Json:
        url = self.env["base"] + "/api/v1" + path
        r = requests.request("POST" if body else "GET", url, json=body, headers={"Authorization": "Bearer " + (token or self.env["jwt"])}, timeout=30)
        assert r.status_code == expect, (r.status_code, r.text[:160])
        assert "no-store" in r.headers["Cache-Control"]
        return r.json()["data"]

    def form(self) -> Json:
        desk = self.call(self.path)
        chunks = self.call(self.sources, {"page": 1})
        assert chunks["source"] == desk["source"]["source"] and len(chunks["items"]) == 1
        part = chunks["items"][0]["source"]
        assert (part["document"], part["chunk"]) == (self.doc, self.chunk)
        return {
            "head": desk["head"],
            "source": chunks["source"],
            "draft": {
                "title": "星引片名",
                "trigger": "片名",
                "exclude": "字幕",
                "inputs": "主角和道具",
                "deliverable": "提供一行片名",
                "checks": [{"source": part, "basis": "direct", "instruction": "片名不超过六字", "kind": "max_chars", "value": "6"}],
                "eligible": "给岚和星仪取片名",
                "unrelated": "只做片名字幕翻译",
                "example": "星仪追风",
            },
        }


def approval(trial: Json) -> Json:
    return {"head": trial["head"], "trial": trial["trial"]["proof"], "confirmed": True}


def test_private_method_review_binds_native_evidence_and_two_examples(search_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    studio = Workshop(search_api, monkeypatch)
    path, call = studio.path, studio.call
    form = studio.form()
    trial = path + "/rehearse"
    publish = path + "/publish"
    source = form["draft"]["checks"][0]
    for field, value in (("document", search_api["foreign_doc"]), ("chunk", search_api["rows"]["dataset"][0]["id"])):
        forged = {**source, "source": {**source["source"], field: value}}
        call(trial, {**form, "draft": {**form["draft"], "checks": [forged]}}, 404)
    bad = call(trial, {**form, "draft": {**form["draft"], "example": "这是一条过长的片名", "unrelated": "取一个片名"}})
    assert bad["trial"]["examples"] == {"positive": True, "negative": False, "checks": [False], "passed": False}
    assert call(publish, approval(bad), 409)["error_code"] == "METHOD_EXAMPLES"
    call(trial, form, 409)
    revision = call(trial, {**form, "head": bad["head"]})
    assert revision["trial"]["examples"]["passed"]
    assert revision["trial"]["citations"][0]["excerpt"] == studio.source_text
    assert studio.source_text not in revision["trial"]["instructions"]
    request = approval(revision)
    call(publish, {**request, "confirmed": False}, 409)
    call(publish, approval(bad), 409)

    def submit(_: int) -> int:
        response = requests.post(search_api["base"] + "/api/v1" + publish, json=request, headers={"Authorization": "Bearer " + search_api["jwt"]}, timeout=30)
        return response.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, [1, 2])) == [200, 409]
    live = call(path)
    active = live["active"]
    assert active["status"] == "current" and active["pin"]["version"] == "1" and not live["trial"]
    with Session(search_api["engine"]) as db:
        records = list(db.scalars(select(CompilationRow).where(CompilationRow.kb_id == studio.kb, CompilationRow.domain == "method")))
        assert len(records) == 1 and studio.source_text not in str(records[0].payload)
    call(path, expect=403, token=search_api["sdk_token"])
    removed = call(path + "/withdraw", {"head": live["head"], "version_id": active["pin"]["version_id"]})
    assert not removed["active"]
    call(publish, request, 409)


def test_knowledge_guidance_disappears_when_an_input_changes(search_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    w = Workshop(search_api, monkeypatch)
    call = w.call
    trial = w.path + "/rehearse"
    publish = w.path + "/publish"
    form = w.form()
    local = {**form["draft"]["checks"][0], "kind": "private_exclude", "value": "LAN-01", "instruction": "不泄露内部代号"}
    form["draft"]["checks"].append(local)
    leaking = {**form, "draft": {**form["draft"], "title": "岚 lan-01"}}
    assert call(trial, leaking, 422)["error_code"] == "METHOD_PRIVATE_VALUE"
    live = call(publish, approval(call(trial, form)))
    pin = live["active"]["pin"]
    scope = {"provider": "knowledge", "space_id": w.kb}
    key = {**scope, "skill_id": pin["skill_id"]}
    find = "/skill-use/discover"
    preview = "/skill-use/preview"
    query = {**scope, "host": "chat", "query": "星引片名"}
    options = call("/skill-use/options")
    assert options["knowledge"] and any(item["id"] == w.kb and item["provider"] == "knowledge" for item in options["spaces"])
    assert call(find, query)["items"][0]["address"] == key
    assert call(find, {**query, "implicit": True})["items"] == []
    for host in ("studio", "chat", "agent"):
        data = call(preview, {"host": host, "address": key, "expected": pin})
        assert data["compiled_node"] == w.node and data["pin"] == pin and "片名不超过六字" in data["context"]["instructions"]
        assert "项目代号" not in str(data) and "LAN-01" not in str(data) and not data["automatic"] and not data["can_render"]
    call(preview, {"host": "agent", "address": key, "files": ["references/proof.md"]}, 404)
    call(preview, {"host": "agent", "address": key, "implicit": True}, 404)

    async def resolve_again(version: Json) -> None:
        async with async_db_connection() as db:
            uses = [Use.model_validate({"pin": version})]
            for host in ("agent", "studio"):
                (item,) = await resolve.activate(db, Actor(w.owner, w.owner), host, uses, lock=True)
                assert item.pin.model_dump() == version

    asyncio.run(resolve_again(pin))
    w.change("片名最多四字。保留星仪。")
    assert call(find, query)["items"] == []
    before = call(w.path)
    assert before["active"]["status"] == "outdated" and before["active"]["changed"] == [0, 1]
    call(preview, {"host": "chat", "address": key, "expected": pin}, 409)
    with pytest.raises(SkillError):
        asyncio.run(resolve_again(pin))
    updated = w.form()
    updated["draft"]["checks"][0].update(value="4", instruction="片名最多四字")
    revision = call(trial, updated)
    new = call(publish, approval(revision))["active"]["pin"]
    assert new["digest"] != pin["digest"] and new["skill_id"] == pin["skill_id"] and new["version"] == "2"
    call(preview, {"host": "studio", "address": key, "expected": pin}, 409)
    asyncio.run(resolve_again(new))
    with Session(w.env["engine"]) as db:
        root = db.get(CompilationRow, (w.owner, w.kb, w.root))
        assert root
        old = root.payload
        root.payload = {**old, "method_generation": {**old["method_generation"], "build": uuid4().hex}}
        db.commit()
        assert call(w.path)["active"]["status"] == "outdated"
        assert call(find, query)["items"] == []
        with pytest.raises(SkillError):
            asyncio.run(resolve_again(new))
        doc = db.get(Document, w.doc)
        assert doc
        doc.status = "0"
        db.commit()
    call(w.path, expect=404)
    assert call(find, query)["items"] == []
    call(preview, {"host": "chat", "address": key}, 404)
    with pytest.raises(SkillError):
        asyncio.run(resolve_again(new))


def recompile(w: Workshop, patch: pytest.MonkeyPatch) -> str:
    """Real queue validation, worker, skill tree, manifest and index. Model and queue are local doubles."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from api.db.db_models import Knowledgebase, Task
    from api.db.services import compilation_task_service as jobs
    from core.svr import knowledge_compilation as worker
    from core.svr.dataset_skill_generator import Raptor

    queue = Mock(return_value=True)
    patch.setattr(jobs.REDIS_CONN, "queue_product", queue)
    patch.setattr(jobs, "has_canceled", lambda _: False)
    patch.setattr(worker, "has_canceled", lambda _: False)
    chat = SimpleNamespace(max_length=8192, async_chat=AsyncMock(return_value="lan-title"))
    summary = AsyncMock(return_value=("岚的片名规范", [0.0, 1.0]))
    patch.setattr(Raptor, "_summarize_texts", summary)
    patch.setattr(worker, "build_named_bundle_async", AsyncMock(return_value=object()))
    patch.setattr(worker, "build_default_bundle_async", AsyncMock(return_value=chat))
    with Session(w.env["engine"]) as db:
        kb = db.get(Knowledgebase, w.kb)
        assert kb
        ok, _ = jobs.queue_compilation(db, kb, w.owner, "skill")
        assert ok
        task = queue.call_args.kwargs["message"]
        assert jobs.admit_compilation(db, task)
        try:
            asyncio.run(worker.run_compilation(db, {**task, "tenant_id": w.owner, "kb_id": w.kb, "language": "zh"}, "skill"))
            assert summary.await_args and summary.await_args.args[0] == [w.source_text]
            manifests = {r.kind: r.payload for r in db.scalars(select(CompilationRow).where(CompilationRow.kb_id == w.kb, CompilationRow.domain == "skill"))}
            assert manifests["skill"]["parts"]
            assert "md_with_weight" not in manifests["skill"]
            w.node = manifests["skill"]["id"]
            w.root = manifests["skill_all"]["id"]
            w.path = f"/datasets/{w.kb}/compiled-methods/{w.node}"
            w.sources = w.path + "/sources/" + w.doc
            assert manifests["skill_all"]["method_generation"]["build"] == task["id"]
            return str(task["id"])
        finally:
            db.rollback()
            row = db.get(Task, task["id"])
            if row:
                db.delete(row)
                db.commit()
            assert db.get(Task, task["id"]) is None


def test_short_chinese_citations_and_tree_revocation(search_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    w = Workshop(search_api, monkeypatch)
    ref = w.form()["draft"]["checks"][0]["source"]
    matching = w.call(w.sources, {"page": 1, "query": " 片名 "})
    assert not matching["more"] and [i["source"] for i in matching["items"]] == [ref]
    assert not w.call(w.sources, {"page": 2, "query": "片名"})["items"]
    assert not w.call(w.sources, {"page": 1, "query": "行星带"})["items"]
    base = f"/datasets/{w.kb}"
    label = base + "/skills/" + w.content["skill_kwd"]
    probe = requests.head(w.env["base"] + "/api/v1" + base + "/skills", headers={"Authorization": "Bearer " + w.env["jwt"]}, timeout=30)
    assert probe.status_code == 200 and probe.content == b"" and "no-store" in probe.headers["Cache-Control"]
    assert w.call(base + "/skills")["skill_with_weight"]
    assert w.call(label)["id"] == w.node
    with Session(w.env["engine"]) as db:
        doc = db.get(Document, w.doc)
        assert doc
        doc.status = "0"
        db.commit()
    w.call(w.sources, {"page": 1, "query": "片名"}, 404)
    probe = requests.head(w.env["base"] + "/api/v1" + base + "/skills", headers={"Authorization": "Bearer " + w.env["jwt"]}, timeout=30)
    assert probe.status_code == 404 and probe.content == b"" and "no-store" in probe.headers["Cache-Control"]
    assert w.call(base + "/skills") is None
    assert w.call(label) is None


def test_generated_manifest_tracks_regeneration_membership_and_cleanup(search_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.db_models import Knowledgebase, UserTenant
    from api.db.services.compilation_service import detach_compilation, restore_compilation

    w = Workshop(search_api, monkeypatch)
    first = recompile(w, monkeypatch)
    call = w.call
    path = w.path
    assert call(path)["source"]["build"] == first
    assert w.node and len(w.node) == 16
    form = w.form()
    prior = call(path + "/publish", approval(call(path + "/rehearse", form)))
    second = recompile(w, monkeypatch)
    assert path == w.path and first != second
    desk = call(path)
    assert desk["source"]["build"] == second and desk["active"]["status"] == "outdated"
    assert desk["active"]["pin"] is None and desk["active"]["version_id"] == prior["active"]["pin"]["version_id"]
    call(path + "/rehearse", {**form, "head": desk["head"]}, 409)
    assert not call(path + "/withdraw", {"head": desk["head"], "version_id": desk["active"]["version_id"]})["active"]
    newest = call(path + "/publish", approval(call(path + "/rehearse", w.form())))
    assert newest["active"]["version"] == 2
    with Session(w.env["engine"]) as db:
        user = db.scalar(select(UserTenant).where(UserTenant.tenant_id == w.owner, UserTenant.user_id == w.owner))
        assert user
        user.status = "0"
        db.commit()

        async def blocked() -> None:
            from api.skills import knowledge_methods

            async with async_db_connection() as private:
                with pytest.raises(SkillError):
                    await knowledge_methods.current(private, Actor(w.owner, w.owner), w.kb, newest["active"]["pin"]["skill_id"], lock=True)

        asyncio.run(blocked())
        user.status = "1"
        db.commit()
        kb = db.get(Knowledgebase, w.kb)
        assert kb
        retired = detach_compilation(db, w.owner, w.kb, w.doc)
        assert sorted(r["domain"] for r in retired) == ["method", "skill", "skill"]
        assert not db.scalar(select(CompilationRow).where(CompilationRow.kb_id == w.kb))
        restore_compilation(db, kb, w.doc, retired)
        restore_compilation(db, kb, w.doc, retired)
        db.commit()
        assert call(path)["active"]["pin"] == newest["active"]["pin"]
        changed = db.get(Document, w.doc)
        assert changed
        changed.content_hash = "c" * 32
        db.commit()
    pending = call(path)
    assert not pending["source"]["current"] and "draft" not in pending["active"]
    call(path + "/rehearse", {**form, "source": pending["source"]["source"], "head": pending["head"]}, 409)
