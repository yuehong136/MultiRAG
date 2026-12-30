"""Production compilation APIs, SQL publication and independent Milvus reads."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from api.apps.deps import get_storage
from api.apps.restful_apis import compilation_api, compilation_template_api, file_commit_api
from api.db.db_models import CompilationRow, CompilationTemplateGroup, CompilationVersion, Document, Knowledgebase, Task, UserTenant, get_async_db
from api.db.joint_services import tenant_model_service
from api.db.services import compilation_task_service as tasks
from api.db.services.compilation_service import detach_compilation, restore_compilation
from api.db.services.compilation_template_group_service import builtin_templates, resolve_pipeline_templates, resolve_templates
from api.identity.principal import AuthenticatedActor, AuthenticationContext, AuthenticationSource, IdentityAssurance, TenantMembershipEvidence, build_principal_from_authenticated_actor
from api.utils.api_utils import async_current_tenant_id, async_current_user
from common import settings
from common.exceptions import TaskCanceledException
from common.raptor_config import TreeRaptorSettings
from core.nlp import search
from tests.support.raptor_storage import raptor_storage as raptor_storage


class Embedding:
    def encode(self, texts: list[str]) -> tuple[list[list[float]], int]:
        return [[0.0, 1.0] for _ in texts], len(texts)


async def test_publish_edit_and_clear(raptor_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = raptor_storage
    tenant, dataset, document, page = (uuid4().hex for _ in range(4))
    current = [tenant]
    queue = Mock(return_value=False)
    monkeypatch.setattr(tasks.REDIS_CONN, "queue_product", queue)
    monkeypatch.setattr(tasks, "has_canceled", lambda _: False)
    monkeypatch.setattr(tenant_model_service, "build_named_bundle_async", AsyncMock(return_value=Embedding()))
    monkeypatch.setattr(search, "index_name_one", lambda *args: env["collection"])
    monkeypatch.setitem(vars(settings), "docStoreConn", env["store"])

    def stored() -> list[dict[str, Any]]:
        return list(env["reader"].query(collection_name=env["collection"], filter=f'kb_id == "{dataset}"', output_fields=["pk", "compile_kwd", "q_2_vec"], consistency_level="Strong"))

    with Session(env["engine"]) as db:
        db.add(Knowledgebase(id=dataset, name="g_owned", tenant_id=tenant, created_by=tenant, embd_id="controlled"))
        db.add(UserTenant(id=uuid4().hex, user_id=tenant, tenant_id=tenant, role="owner", invited_by=tenant))
        db.commit()

    app = FastAPI()
    for router in (compilation_api.router, compilation_template_api.router, file_commit_api.router):
        app.include_router(router, prefix="/api/v1")
    engine = create_async_engine(env["engine"].url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def session() -> AsyncIterator[AsyncSession]:
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_async_db] = session
    app.dependency_overrides[get_storage] = lambda: object()
    app.dependency_overrides[async_current_tenant_id] = lambda: current[0]
    app.dependency_overrides[async_current_user] = lambda: build_principal_from_authenticated_actor(
        actor=AuthenticatedActor(platform_user_id=current[0]),
        membership=TenantMembershipEvidence(platform_user_id=current[0], tenant_id=current[0]),
        authentication=AuthenticationContext(source=AuthenticationSource.WEB_SESSION, assurance=IdentityAssurance.AUTHENTICATED, validated_at=datetime.now(UTC)),
    )
    groups = "/api/v1/compilation-template-groups"
    base = f"/api/v1/datasets/{dataset}"
    url = base + "/artifacts/concept/mars"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for retired_probe in ("/any_artifact", "/any_skill", "/artifacts_topics"):
                assert (await client.get(base + retired_probe)).status_code == 404
            for resource in ("/artifacts", "/skills"):
                missing = await client.head(base + resource)
                assert missing.status_code == 404 and missing.content == b"" and missing.headers["Cache-Control"] == "private, no-store"
            templates = (await client.get("/api/v1/compilation-templates/builtins")).json()["data"]
            assert {item["kind"] for item in templates} == {"tree", "knowledge_graph", "timeline", "page_index", "mind_map", "wiki", "session_graph", "session_essence"}
            configs = {item["kind"]: item["config"] for item in templates}
            assert {kind for kind, cfg in configs.items() if cfg.get("rechunk_rules")} == {"knowledge_graph", "timeline", "page_index", "mind_map", "session_graph", "session_essence"}
            assert configs["wiki"]["mode"] == "entity" and all("mode" not in cfg for kind, cfg in configs.items() if kind != "wiki")
            assert "heading hierarchy" in configs["page_index"]["rechunk_rules"]
            assert not any(cfg.get("rechunk") for cfg in configs.values())
            selected = [{"kind": k, "name": k, "config": {**configs[k], "rechunk": True}} for k in ("knowledge_graph", "timeline")]
            created = (await client.post(groups, json={"name": "Semantic", "templates": selected})).json()["data"]
            target = f"{groups}/{created['id']}"
            first_enabled, second_enabled = created["templates"]
            assert [row["config"] for row in created["templates"]] == [row["config"] for row in selected]
            for invalid in ({"rechunk": "true"}, {"rechunk": 0}, {"rechunk_rules": []}, {"rechunk_rules": None}):
                malformed = {**first_enabled, "config": {**first_enabled["config"], **invalid}}
                assert (await client.put(target, json={"templates": [malformed]})).status_code == 422
                assert (await client.post(groups, json={"name": "Invalid", "templates": [{**selected[0], "config": malformed["config"]}]})).status_code == 422
                assert (await client.get(target)).json()["data"]["templates"] == created["templates"]
            cleared = {**first_enabled, "config": {**first_enabled["config"], "rechunk": False, "rechunk_rules": ""}}
            updated = [cleared, second_enabled]
            assert (await client.put(target, json={"templates": updated})).json()["data"]["templates"] == updated
            with Session(env["engine"]) as db:
                assert db.get(CompilationTemplateGroup, created["id"]).templates == updated
            current[0] = uuid4().hex
            assert (await client.get(target)).json()["code"] != 0
            assert (await client.put(target, json={"templates": [second_enabled]})).json()["code"] != 0
            current[0] = tenant
            assert (await client.get(target)).json()["data"]["templates"] == updated
            assert (await client.delete(target)).json()["code"] == 0
            retired = {"name": "Blank", "kind": "empty", "config": {"kind": "empty"}}
            assert (await client.post(groups, json={"name": "Former", "templates": [retired]})).json()["code"] != 0
            legacy_group, legacy_child = uuid4().hex, uuid4().hex
            with Session(env["engine"]) as db:
                db.add(CompilationTemplateGroup(id=legacy_group, tenant_id=tenant, name="Legacy", scope="file", templates=[{**retired, "id": legacy_child}]))
                db.commit()
            retained = (await client.put(f"{groups}/{legacy_group}", json={"name": "Previous", "templates": [{**retired, "id": legacy_child}]})).json()["data"]
            assert retained["templates"][0]["id"] == legacy_child and retained["templates"][0]["kind"] == "empty"
            assert (await client.delete(f"{groups}/{legacy_group}")).json()["code"] == 0
            presets = (await client.get("/api/v1/compilation-templates/wiki-presets")).json()["data"]
            assert [row["id"] for row in presets] == ["brand", "engineering", "general", "market", "product", "user_interview"]
            preset = presets[1]
            assert all(set(row) == {"id", "topic", "instruction", "example"} for row in presets)
            config = {"global_rules": "Cite this document", "instruction": preset["instruction"] + "\n\nKeep sections short.", "example": preset["example"]}
            for invalid in ({"page_example": "retired"}, {"instruction": True}, {"example": 7}):
                response = await client.post(groups, json={"name": "Bad layout", "templates": [{"name": "Mars", "kind": "wiki", "config": invalid}]})
                assert response.status_code == 422
            assert all(config.values())
            group = (await client.post(groups, json={"name": "wiki", "templates": [{"id": "wiki", "name": "Mars", "kind": "wiki", "config": config}]})).json()["data"]
            assert group["templates"][0]["config"].items() >= config.items()
            group_id = group["id"]
            group_url = f"{groups}/{group_id}"
            saved = group["templates"][0]
            assert saved["config"]["mode"] == "entity"
            for value, expected in ((" TOPIC ", "topic"), (None, "entity"), ("  ", "entity"), ("entity", "entity")):
                child = {**saved, "config": {**config, "mode": value}}
                response = await client.put(group_url, json={"templates": [child]})
                assert response.json()["data"]["templates"][0]["config"] == {**saved["config"], "mode": expected}
                assert (await client.get(group_url)).json()["data"] == response.json()["data"]
                with Session(env["engine"]) as check:
                    record = check.get(CompilationTemplateGroup, group_id)
                    assert record is not None and record.templates[0]["config"]["mode"] == expected
            invalid_modes: list[dict[str, Any]] = [{"mode": True}, {"mode": 0}, {"mode": []}, {"mode": "plan"}, {"plan": False}, {"plan": None, "mode": "entity"}]
            for invalid_mode in invalid_modes:
                child = {**saved, "config": {**config, **invalid_mode}}
                assert (await client.put(group_url, json={"templates": [child]})).status_code == 422
                assert (await client.post(groups, json={"name": "Invalid Wiki", "templates": [{**child, "id": "wiki"}]})).status_code == 422
                assert (await client.get(group_url)).json()["data"]["templates"] == group["templates"]
            edited = (await client.put(f"{groups}/{group_id}", json={"name": "Planets"})).json()["data"]
            assert edited["templates"] == group["templates"] and edited["scope"] == "dataset"
            tree = {"kind": "tree", "name": "Root", "config": {"raptor": {}}}
            new = (await client.post(groups, json={"name": "Trees", "templates": [tree]})).json()["data"]
            path = f"{groups}/{new['id']}"
            key = new["templates"][0]["id"]
            assert new["templates"][0]["config"]["raptor"] == TreeRaptorSettings().model_dump()
            for invalid in ({"tree_order": 4}, {"threshold": 0.1}, {"random_seed": 0}, {"max_token": 511}, {"clustering_threshold": "0.3"}, {"clustering_ratio": 1.1}, {"clustering_threshold": False}):
                body = [{**tree, "id": key, "config": {"raptor": invalid}}]
                rejected = await client.put(path, json={"templates": body})
                assert rejected.status_code == 422 and next(iter(invalid)) in rejected.text
                assert (await client.get(path)).json()["data"]["templates"] == new["templates"]
            controls = {"clustering_threshold": 0, "clustering_ratio": 1, "max_token": 2048}
            changed = [{**tree, "id": key, "config": {"raptor": controls}}]
            assert (await client.put(path, json={"templates": changed})).json()["code"] == 0
            assert (await client.get(path)).json()["data"]["templates"][0]["config"]["raptor"] == {**TreeRaptorSettings().model_dump(), **controls}
            legacy = (await client.put(path, json={"templates": [{**tree, "name": "Renamed"}]})).json()["data"]
            assert legacy["templates"][0]["id"] == key
            mixed = [tree, {**tree, "name": "Moved", "id": key}]
            saved = (await client.put(path, json={"templates": mixed})).json()["data"]
            first, second = saved["templates"]
            assert first["id"] != key and second["id"] == key
            for invalid in (key, "wiki", group["templates"][0]["id"]):
                rejected = await client.put(path, json={"templates": [{**tree, "id": invalid}, mixed[1]]})
                assert rejected.json()["code"] != 0
                assert (await client.get(path)).json()["data"]["templates"] == saved["templates"]
            assert (await client.put(path, json={"templates": [mixed[1]]})).json()["data"]["templates"] == [second]
            assert (await client.delete(path)).json()["code"] == 0
            current[0] = uuid4().hex
            assert (await client.get(f"{groups}/{group_id}")).json()["code"] != 0
            assert (await client.get(url)).status_code == 404
            drift_url = base + "/artifacts/alteration"
            assert (await client.get(drift_url)).status_code == 404
            current[0] = tenant
            with Session(env["engine"]) as db:
                config = {"compilation_template_group_id": [group_id]}
                db.get(Knowledgebase, dataset).parser_config = config
                db.commit()
            denied = (await client.delete(f"{groups}/{group_id}")).json()
            assert denied["code"] != 0 and "datasets" in denied["message"]
            with Session(env["engine"]) as db:
                db.get(Knowledgebase, dataset).parser_config = {}
                db.add(Document(id=document, kb_id=dataset, name="source.txt", type="txt", parser_id="naive", parser_config=config, created_by=tenant, run="3"))
                db.commit()
                kb = db.get(Knowledgebase, dataset)
                drift = await client.get(drift_url)
                assert drift.headers["cache-control"] == "private, no-store"
                assert drift.json()["data"] == {"involved_doc_ids": [], "eligible_doc_ids": [document], "newly_uploaded_doc_ids": [document], "removed_doc_ids": [], "newly_uploaded": 1, "removed": 0}
                assert not tasks.queue_compilation(db, kb, tenant, "wiki")[0]
                assert db.get(Knowledgebase, dataset).wiki_task_id is None
                assert db.scalar(select(Task.id)) is None
                queue.return_value = True
                ok, receipt = tasks.queue_compilation(db, kb, tenant, "wiki")
                assert ok and receipt["task_id"] == kb.wiki_task_id
                assert tasks.admit_compilation(db, queue.call_args.kwargs["message"])
                task = {"id": receipt["task_id"], "tenant_id": tenant, "kb_id": dataset}
                sources = [{"id": document, "templates": resolve_templates(db, tenant, config)}]
                row = {
                    "id": page,
                    "doc_id": dataset,
                    "kb_id": dataset,
                    "compile_kwd": "wiki_page",
                    "page_type_kwd": "concept",
                    "title_kwd": "Mars",
                    "slug_kwd": "concept/mars",
                    "topic_kwd": "Solar System",
                    "content_with_weight": "Mars",
                    "q_2_vec": [1.0, 0.0],
                    "source_doc_ids": [document],
                }
                tasks.publish(db, task, "wiki", [row], sources)
            assert (await client.get(drift_url)).json()["data"] == {
                "involved_doc_ids": [document],
                "eligible_doc_ids": [document],
                "newly_uploaded_doc_ids": [],
                "removed_doc_ids": [],
                "newly_uploaded": 0,
                "removed": 0,
            }
            with Session(env["engine"]) as db:
                prior = db.scalar(select(CompilationRow.payload))
                assert "content_with_weight" not in prior and "q_2_vec" not in prior
                assert [r["pk"] for r in stored()] == prior["parts"]
                assert db.scalar(select(CompilationVersion.snapshot))["content_after"] == "Mars"
                published = db.get(Knowledgebase, dataset)
                assert published.wiki_task_id == task["id"] and published.wiki_task_finish_at is not None
                assert published.skill_task_id is None and published.skill_task_finish_at is None
                # An aborted commit must discard staged keys without touching the visible version.
                with monkeypatch.context() as fail:
                    fail.setattr(db, "commit", Mock(side_effect=RuntimeError("commit failed")))
                    with pytest.raises(RuntimeError, match="commit failed"):
                        tasks.publish(db, task, "wiki", [{**row, "content_with_weight": "discard"}], sources)
                with monkeypatch.context() as cancel:
                    cancel.setattr(tasks, "has_canceled", Mock(side_effect=[False, True]))
                    with pytest.raises(TaskCanceledException):
                        tasks.publish(db, task, "wiki", [{**row, "content_with_weight": "cancel"}], sources)
                assert [r["pk"] for r in stored()] == prior["parts"]
                db.get(Task, task["id"]).progress = 1.0
                db.commit()
            with Session(env["engine"]) as db:
                db.get(Document, document).status = "0"
                db.commit()
                assert (await client.get(drift_url)).json()["data"]["removed_doc_ids"] == [document]
                db.get(Document, document).status = "1"
                db.commit()

            assert (await client.delete(f"{groups}/{group_id}")).json()["code"] != 0
            detail = (await client.get(url)).json()["data"]
            assert detail["content_md_rendered"] == "Mars" and detail["slug"] == "mars" and detail["can_edit"]
            assert (await client.get(base + "/artifacts/concept/concept/mars")).status_code == 404
            assert (await client.put(base + "/artifacts/concept/concept/mars", json={"content_md": "wrong"})).status_code == 404
            for path in ("/artifacts", "/artifacts/topics"):
                for query in ("page_size=200", "page=1&page=2", "page_size=3.0", "page=9223372036854775807"):
                    assert (await client.get(base + path + "?" + query)).status_code == 422
            present = await client.head(base + "/artifacts")
            assert present.status_code == 200 and present.content == b"" and present.headers["Cache-Control"] == "private, no-store"
            topics = (await client.get(base + "/artifacts/topics")).json()["data"]
            assert topics["total"] == 1 and topics["items"][0]["topic"] == "Solar System"
            filtered = (await client.get(base + "/artifacts", params={"topic": " Solar System ", "page_type": "concept"})).json()["data"]
            assert filtered["total"] == 1 and filtered["items"][0]["topic"] == "Solar System"
            assert filtered["items"][0]["slug"] == "mars"
            with Session(env["engine"]) as db:
                doc = db.get(Document, document)
                assert doc is not None
                doc.status = "0"
                db.commit()
                try:
                    assert (await client.head(base + "/artifacts")).status_code == 404
                    assert (await client.get(url)).status_code == 404
                    for path in ("/artifacts", "/artifacts/topics"):
                        assert (await client.get(base + path)).json()["data"] == {"items": [], "total": 0}
                finally:
                    doc.status = "1"
                    db.commit()
            for params in ({"topic": "Solar"}, {"topic": "Solar System", "page_type": "entity"}):
                assert (await client.get(base + "/artifacts", params=params)).json()["data"] == {"total": 0, "items": []}
            external = f"[other](https://other.invalid/artifact/{dataset}/concept/jupiter)"
            literal = f"`[example](artifact/{dataset}/entity/image)`"
            body = {
                "content_md": f"New [[concept/earth]] [red-dwarf](/artifact/{dataset}/entity/red-dwarf) [[concept/earth|Gaia]] {external} {literal}",
                "title": "Update",
                "comments": "Link Earth",
            }
            expected = f"New [Earth](artifact/{dataset}/concept/earth) [Red Dwarf](artifact/{dataset}/entity/red-dwarf) [Gaia](artifact/{dataset}/concept/earth) {external} {literal}"
            for _ in range(2):
                response = (await client.put(url, json=body)).json()["data"]
                assert response["outlinks"] == ["concept/earth", "entity/red-dwarf"] and response["topic"] == "Solar System"
                assert response["content_md_rendered"] == expected
                body["content_md"] = response["content_md_rendered"]
            edited = (await client.get(url)).json()["data"]
            assert edited["outlinks"] == ["concept/earth", "entity/red-dwarf"] and edited["content_md_rendered"] == expected
            revisions = (await client.get(base + "/commits", params={"slug": "concept/mars"})).json()["data"]
            assert revisions["total"] == 2
            summary = revisions["commits"][0]
            assert summary["title"] == body["title"] and summary["comments"] == body["comments"]
            assert summary["slug"] == "concept/mars" and summary["page_type_kwd"] == "concept"
            assert "diff" not in summary and "content_after" not in summary
            assert (await client.get(base + "/commits", params={"slug": "concept/absent"})).json()["data"]["total"] == 0
            latest = (await client.get(base + "/commits/" + revisions["commits"][0]["id"])).json()["data"]
            assert "-Mars" in latest["diff"] and latest["content_after"] == response["content_md_rendered"]
            assert len((await client.get(f"/api/v1/workspace-files/{page}/versions")).json()["data"]) == 2
            readback = stored()
            assert len(readback) == 1 and readback[0]["pk"] not in prior["parts"]
            assert list(readback[0]["q_2_vec"]) == [0.0, 1.0]
            current[0] = uuid4().hex
            assert (await client.get(base + "/commits")).status_code == 404
            assert (await client.get(base + "/artifacts/topics")).status_code == 404
            assert (await client.head(base + "/artifacts")).status_code == 404
            assert (await client.delete(base + "/artifacts")).status_code == 404
            current[0] = tenant
            with Session(env["engine"]) as db:
                assert detach_compilation(db, tenant, dataset, uuid4().hex) == []
                retired = detach_compilation(db, tenant, dataset, document)
                assert len(retired) == 1 and retired[0]["payload"]["parts"] == [readback[0]["pk"]]
                db.commit()
            assert (await client.get(url)).status_code == 404
            with Session(env["engine"]) as db:
                restore_compilation(db, db.get(Knowledgebase, dataset), document, retired)
                db.commit()
            assert (await client.get(url)).json()["data"]["content_md_rendered"] == latest["content_after"]
            assert (await client.delete(base + "/artifacts")).json()["data"]["deleted"] == {"wiki_page": 1}
            assert (await client.head(base + "/artifacts")).status_code == 404
            assert (await client.get(url)).status_code == 404
            with Session(env["engine"]) as db:
                assert db.scalar(select(CompilationRow.id)) is None
                assert db.scalar(select(CompilationVersion.id)) is not None
                db.delete(db.get(Knowledgebase, dataset))
                db.commit()
            with Session(env["engine"]) as db:
                assert db.scalar(select(CompilationVersion.id)) is None
            assert not stored()
            env["record"]["readbacks"].append({"dataset": dataset, "edited_key": readback[0]["pk"], "revisions": revisions["total"], "remaining_keys": []})
            env["save"]()
    finally:
        await engine.dispose()


async def test_worker_recompiles_from_milvus_and_reuses_only_published_artifacts(raptor_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Check warm reuse, parallel mapping, provenance and a failed rebuild against SQL and ANN."""
    import asyncio
    import json
    from types import SimpleNamespace

    from api.db.db_models import CompilationTemplateGroup, UserCanvas
    from core.advanced_rag.knowlege_compile import wiki
    from core.svr import knowledge_compilation as worker
    from core.utils.compilation_index import CompilationIndex

    env = raptor_storage
    tenant, kb, doc, chunk, group_id, template = (uuid4().hex for _ in range(6))
    name = "wiki_owned"
    queue = Mock(return_value=True)
    monkeypatch.setattr(tasks.REDIS_CONN, "queue_product", queue)
    monkeypatch.setattr(tasks, "has_canceled", lambda _: False)
    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    monkeypatch.setattr(search, "index_name_one", lambda *args: env["collection"])
    monkeypatch.setattr(search, "db_connection", lambda: Session(env["engine"]))
    monkeypatch.setitem(vars(settings), "docStoreConn", env["store"])
    monkeypatch.setitem(vars(settings), "retriever", search.Dealer(env["store"]))
    chat = SimpleNamespace(max_length=8192, async_chat=AsyncMock(return_value="# Mars\n\nA planet. [[concept/mars]] [[entity/red-dwarf]]"))
    monkeypatch.setattr(worker, "build_named_bundle_async", AsyncMock(return_value=Embedding()))
    monkeypatch.setattr(worker, "build_default_bundle_async", AsyncMock(return_value=chat))
    extract = AsyncMock(
        side_effect=[
            {"entities": [{"name": "Mars", "type": "planet", "source_chunk_id": "C1", "description": "A planet"}]},
            {"pages": [{"action": "CREATE", "slug": "concept/mars", "page_type": "concept", "title": "The Red Planet", "topic": "  Solar System  ", "entity_names": ["Mars"]}]},
        ]
    )
    monkeypatch.setattr(wiki, "gen_json", extract)
    config = {"compilation_template_group_id": [group_id]}
    with Session(env["engine"]) as db:
        db.add(Knowledgebase(id=kb, name=name, tenant_id=tenant, created_by=tenant, embd_id="controlled"))
        db.add(UserTenant(id=uuid4().hex, user_id=tenant, tenant_id=tenant, role="owner", invited_by=tenant))
        db.add(CompilationTemplateGroup(id=group_id, tenant_id=tenant, name="Planets", scope="dataset", templates=[{"name": "Mars", "id": template, "kind": "wiki", "config": {"mode": "topic"}}]))
        db.add(Document(id=doc, kb_id=kb, name="source.txt", type="txt", parser_id="naive", parser_config=config, created_by=tenant, run="3"))
        db.commit()
    source = {"id": chunk, "doc_id": doc, "kb_id": kb, "content_with_weight": "Mars is a planet.", "available_int": 1, "q_2_vec": [1.0, 0.0], "extra": {}}
    assert not env["store"].insert([source], env["collection"], kb)
    old = []
    for _ in range(2):
        with Session(env["engine"]) as db:
            ok, _receipt = tasks.queue_compilation(db, db.get(Knowledgebase, kb), tenant, "wiki")
            assert ok
            message = queue.call_args.kwargs["message"]
            assert tasks.admit_compilation(db, message)
            assert message["doc_ids"] == [doc]
            await worker.run_compilation(db, {**message, "tenant_id": tenant, "kb_id": kb, "language": "en"}, "wiki")
            db.get(Task, message["id"]).progress = 1
            db.commit()
        with Session(env["engine"]) as reader:
            live = list(reader.scalars(select(CompilationRow.payload).where(CompilationRow.kb_id == kb)))
            assert live and all("content_with_weight" not in m for m in live)
        index = CompilationIndex(tenant, kb, name)
        assert not index.rank(old, [0.0, 1.0], 1)
        (page,) = index.read(index.rank(live, [0.0, 1.0], 1, 0.9))
        assert page["topic_kwd"] == "Solar System"
        assert f"[The Red Planet](artifact/{kb}/concept/mars) Red Dwarf" in page["content_with_weight"]
        assert page["outlinks_kwd"] == ["concept/mars"]
        assert "entity/red-dwarf" not in page["content_with_weight"]
        plan, draft = (json.loads(index.read([next(m for m in live if m["compile_kwd"] == kind)])[0]["content_with_weight"]) for kind in ("wiki_compilation_plan", "wiki_page_draft"))
        assert plan["estimated_page_count"] == len(plan["pages"]) == 1
        assert plan["pages"][0]["slug"] == draft["slug"] == page["slug_kwd"]
        assert draft["outlinks"] == ["concept/mars"] and "[[entity/red-dwarf]]" in draft["content_md_raw"]
        assert draft["content_md_rendered"] == page["content_with_weight"]
        (folder_manifest,) = [m for m in live if m["compile_kwd"] == "wiki_page_topic"]
        (folder,) = index.read([folder_manifest])
        assert folder["content_with_weight"] == folder["topic_kwd"] == "Solar System"
        assert folder["slug_kwd"] == "topic/solar-system" and not folder_manifest.get("vector_field")
        if old:
            assert [m["id"] for m in old if m["compile_kwd"] == "wiki_page_topic"] == [folder["id"]]
        assert page["compile_kwd"] == "wiki_page" and page["source_chunk_ids"] == [chunk] and "A planet" in page["content_with_weight"]
        physical = env["reader"].query(env["collection"], filter=f'kb_id == "{kb}"', output_fields=["pk"], consistency_level="Strong")
        assert {r["pk"] for r in physical} == {chunk, *(part for row in live for part in row["parts"])}
        old = live
    assert extract.await_count == 2 and chat.async_chat.await_count == 1

    # Adding a source reuses the first MAP. A same-ID template change below invalidates both.
    doc2, chunk2 = uuid4().hex, uuid4().hex
    with Session(env["engine"]) as db:
        flow_id = uuid4().hex
        params = {"compilation_template_group_id": group_id}
        dsl = {"components": {"Compiler:wiki": {"obj": {"component_name": "Compiler", "params": params}}}}
        db.add(UserCanvas(id=flow_id, user_id=tenant, title="Pipeline sources", dsl=dsl, canvas_category="dataflow_canvas"))
        db.add(Document(id=doc2, kb_id=kb, name="color.txt", type="txt", parser_id="naive", parser_config={}, pipeline_id=flow_id, created_by=tenant, run="3"))
        db.commit()
    assert not env["store"].insert([{**source, "id": chunk2, "doc_id": doc2, "content_with_weight": "Mars is red."}], env["collection"], kb)
    mapping: asyncio.Barrier | None = None
    seen: set[str] = set()

    async def parallel_extract(system: str, prompt: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        if system == wiki.WIKI_MAP_SYSTEM:
            text = next(text for text in ("Mars is red.", "Mars is a planet.") if text in prompt)
            seen.add(text)
            if mapping is not None:
                await asyncio.wait_for(mapping.wait(), timeout=10)
            return {"entities": [{"name": "Mars", "type": "planet", "source_chunk_id": "C1", "description": text}]}
        assert seen == ({"Mars is red.", "Mars is a planet."} if mapping is not None else {"Mars is red."})
        assert system == wiki.WIKI_PLAN_PLANNING_SYSTEM
        return {"pages": [{"action": "CREATE", "slug": "concept/mars", "page_type": "concept", "title": "The Red Planet", "topic": "Solar System", "entity_names": ["Mars"]}]}

    extract.side_effect = parallel_extract

    async def rebuild() -> None:
        with Session(env["engine"]) as db:
            ok, _receipt = tasks.queue_compilation(db, db.get(Knowledgebase, kb), tenant, "wiki")
            assert ok
            message = queue.call_args.kwargs["message"]
            assert tasks.admit_compilation(db, message)
            assert sorted(message["doc_ids"]) == sorted([doc, doc2])
            try:
                await worker.run_compilation(db, {**message, "tenant_id": tenant, "kb_id": kb, "language": "en"}, "wiki")
            except (RuntimeError, ValueError):
                # This fixture invokes the worker without the queue executor.
                # Mark its failed task terminal before admitting a retry.
                db.rollback()
                db.get(Task, message["id"]).progress = -1
                db.commit()
                raise
            db.get(Task, message["id"]).progress = 1
            db.commit()

    await rebuild()
    assert extract.await_count == 4 and chat.async_chat.await_count == 2
    assert seen == {"Mars is red."}
    with Session(env["engine"]) as db:
        active = db.get(CompilationTemplateGroup, group_id)
        assert active is not None
        active.templates = [{**active.templates[0], "config": {"mode": "topic", "global_rules": "Retain planet names."}}]
        db.commit()
    seen.clear()
    mapping = asyncio.Barrier(2)
    await rebuild()
    assert extract.await_count == 7 and chat.async_chat.await_count == 3
    with Session(env["engine"]) as reader:
        published = list(reader.scalars(select(CompilationRow.payload).where(CompilationRow.kb_id == kb)))
    (page,) = index.read([row for row in published if row["compile_kwd"] == "wiki_page"])
    assert set(page["source_chunk_ids"]) == {chunk, chunk2}
    assert set(page["source_doc_ids"]) == {doc, doc2}
    derived = {row["compile_kwd"]: row for row in published}
    for kind in ("wiki_page", "wiki_page_topic", "wiki_page_draft", "wiki_reduce_result", "wiki_compilation_plan"):
        assert set(derived[kind]["source_doc_ids"]) == {doc, doc2}
    assert {r["doc_id"]: r["source_doc_ids"] for r in published if r["compile_kwd"] == "wiki_map_extract"} == {doc: [doc], doc2: [doc2]}
    # Replan the same published sources with only an invalid response. No
    # partial plan or draft can replace the last readable publication.
    with monkeypatch.context() as planned:
        planned.setattr(wiki, "_wiki_load_plan_resume", AsyncMock(return_value=None))
        planned.setattr(wiki, "gen_json", AsyncMock(return_value={"pages": [{"action": "CREATE", "slug": "concept/mars", "title": "Mars", "page_type": "concept"}]}))
        with pytest.raises(ValueError, match="no valid pages"):
            await rebuild()
        with Session(env["engine"]) as reader:
            unchanged = list(reader.scalars(select(CompilationRow.payload).where(CompilationRow.kb_id == kb)))
        assert sorted(unchanged, key=lambda row: row["id"]) == sorted(published, key=lambda row: row["id"])
        assert index.read([derived["wiki_page"]])[0]["content_with_weight"] == page["content_with_weight"]
    monkeypatch.setattr(wiki, "wiki_reduce_from_extracts", AsyncMock(side_effect=RuntimeError("failed reduction")))
    with pytest.raises(RuntimeError, match="failed reduction"):
        await rebuild()
    with Session(env["engine"]) as reader:
        remaining = list(reader.scalars(select(CompilationRow.payload).where(CompilationRow.kb_id == kb)))
    assert sorted(remaining, key=lambda row: row["id"]) == sorted(published, key=lambda row: row["id"])
    physical = env["reader"].query(env["collection"], filter=f'kb_id == "{kb}"', output_fields=["pk"], consistency_level="Strong")
    assert {r["pk"] for r in physical} == {chunk, chunk2, *(part for row in published for part in row["parts"])}


@pytest.mark.parametrize("pipeline", [False, True])
async def test_session_essence_replaces_only_its_document_in_milvus(raptor_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch, pipeline: bool) -> None:
    from types import SimpleNamespace

    import xxhash

    from api.db.db_models import CompilationTemplateGroup
    from api.db.services.compilation_template_group_service import builtin_templates
    from core.advanced_rag.knowlege_compile import structure, wiki
    from core.flow import pipeline as flow
    from core.flow.compiler import compiler
    from core.svr import knowledge_compilation as worker
    from core.svr import task_executor
    from core.utils.compilation_index import CompilationIndex

    class SessionEmbedding:
        def encode(self, texts: list[str]) -> tuple[list[list[float]], int]:
            return [[0.0, 1.0] if "synthesized" in text else [1.0, 0.0] for text in texts], len(texts)

    env = raptor_storage
    tenant, kb, doc, chunk, group_id, template = (uuid4().hex for _ in range(6))
    name = "session_owned"
    monkeypatch.setattr(tasks, "has_canceled", lambda _: False)
    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    monkeypatch.setattr(search, "index_name_one", lambda *args: env["collection"])
    monkeypatch.setattr(search, "db_connection", lambda: Session(env["engine"]))
    monkeypatch.setitem(vars(settings), "docStoreConn", env["store"])
    monkeypatch.setitem(vars(settings), "retriever", search.Dealer(env["store"]))
    chat = SimpleNamespace(max_length=8192, async_chat=AsyncMock(side_effect=["First synthesized decision.", "Second synthesized decision."]))
    monkeypatch.setattr(worker, "build_named_bundle_async", AsyncMock(return_value=SessionEmbedding()))
    monkeypatch.setattr(worker, "build_default_bundle_async", AsyncMock(return_value=chat))
    monkeypatch.setattr(structure, "gen_json", AsyncMock(side_effect=[{"items": [{"name": "Migration", "type": "topic"}]}, {"items": []}] * 2))
    monkeypatch.setattr(
        wiki,
        "gen_json",
        AsyncMock(return_value={"pages": [{"action": "CREATE", "topic": "Migration", "slug": "topic/migration", "title": "Migration", "page_type": "topic", "entity_names": ["Migration"]}]}),
    )
    cfg = next(t["config"] for t in builtin_templates() if t["kind"] == "session_essence")
    text = "Migration begins in May."
    model_id = uuid4().hex
    if pipeline:
        chunk = xxhash.xxh64((text + doc).encode()).hexdigest()
        monkeypatch.setattr(flow, "db_connection", lambda: Session(env["engine"]))
        monkeypatch.setattr(compiler, "db_connection", lambda: Session(env["engine"]))
        monkeypatch.setattr(task_executor, "has_canceled", lambda _: False)

        async def bundle(owner: str, kind: str, ref: str, **kwargs: Any) -> Any:
            assert owner == tenant
            if kind == "embedding":
                return SessionEmbedding()
            assert ref == model_id and kwargs["lang"] == "en"
            return chat

        monkeypatch.setattr(worker, "build_named_bundle_async", bundle)
    with Session(env["engine"]) as db:
        db.add(Knowledgebase(id=kb, name=name, tenant_id=tenant, created_by=tenant, embd_id="controlled"))
        db.add(CompilationTemplateGroup(id=group_id, tenant_id=tenant, name="Decisions", scope="file", templates=[{"name": "Decisions", "id": template, "kind": "session_essence", "config": cfg}]))
        db.add(Document(id=doc, kb_id=kb, name="session.txt", type="txt", parser_id="naive", parser_config={} if pipeline else {"compilation_template_group_id": [group_id]}, created_by=tenant))
        db.commit()
    selected = []
    if pipeline:
        params = {"llm_id": model_id, "compilation_template_id": template, "outputs": {"chunks": {"type": "Array<Object>", "value": []}}}
        node = {"obj": {"component_name": "Compiler", "params": params}, "upstream": [], "downstream": []}
        canvas = flow.Pipeline({"components": {"Compiler:fixture": node}}, tenant_id=tenant, doc_id=doc, language="en")
        component = canvas.get_component_obj("Compiler:fixture")
        component.callback = Mock()
        result = await component.invoke(chunks=[{"text": text}])
        assert result["chunks"] == [{"id": chunk, "doc_id": doc, "text": text}] and "_ERROR" not in result
        selected = list(canvas.compilation_templates.values())
        assert [t["id"] for t in selected] == [template]
    source = {"id": chunk, "doc_id": doc, "kb_id": kb, "content_with_weight": text, "available_int": 1, "q_2_vec": [1.0, 0.0], "extra": {}}
    assert not env["store"].insert([source], env["collection"], kb)
    old = []
    for expected in ("First", "Second"):
        task = {"id": uuid4().hex, "doc_id": doc, "tenant_id": tenant, "kb_id": kb, "language": "en"}
        with Session(env["engine"]) as db:
            db.add(Task(id=task["id"], doc_id=doc))
            db.commit()
            if pipeline:
                await task_executor._compile_document(db, task, env["collection"], pipeline_templates=selected)
            else:
                await worker.run_compilation(db, task, "structure")
            db.get(Task, task["id"]).progress = 1
            db.commit()
        with Session(env["engine"]) as reader:
            live = list(reader.scalars(select(CompilationRow.payload).where(CompilationRow.kb_id == kb)))
            assert {r["compile_kwd"] for r in live} == {"hypergraph", "essence"}
            assert all("content_with_weight" not in r and "q_2_vec" not in r for r in live)
        index = CompilationIndex(tenant, kb, name)
        assert not index.rank(old, [0.0, 1.0], 1)
        (hit,) = index.read(index.rank(live, [0.0, 1.0], 5, 0.95))
        assert hit["compile_kwd"] == "essence" and hit["source_chunk_ids"] == [chunk] and hit["doc_id"] == doc
        assert expected in hit["content_with_weight"] and hit["compilation_template_ids"] == [template]
        physical = env["reader"].query(env["collection"], filter=f'kb_id == "{kb}"', output_fields=["pk", "compile_kwd", "q_2_vec"], consistency_level="Strong")
        assert {r["pk"] for r in physical} == {chunk, *(part for row in live for part in row["parts"])}
        assert [list(r["q_2_vec"]) for r in physical if r["compile_kwd"] == "essence"] == [[0.0, 1.0]]
        assert worker.load_chunks(tenant, kb, doc) == [{"id": chunk, "doc_id": doc, "content_with_weight": source["content_with_weight"]}]
        old = live
    if pipeline:
        with Session(env["engine"]) as db:
            group_row = db.get(CompilationTemplateGroup, group_id)
            original = group_row.templates
            group_row.templates = []
            db.add(Task(id=(expired := uuid4().hex), doc_id=doc))
            db.commit()
            with pytest.raises(TaskCanceledException, match="selection unavailable"):
                tasks.publish(db, {**task, "id": expired}, "structure", [{"id": "stale"}], [{"id": doc, "bound_templates": [], "templates": selected}])
            db.rollback()
            db.add(CompilationTemplateGroup(id=uuid4().hex, tenant_id=tenant, name="Moved", scope="file", templates=original))
            db.commit()
            with pytest.raises(TaskCanceledException, match="selection changed"):
                tasks.publish(db, {**task, "id": expired}, "structure", [{"id": "stale"}], [{"id": doc, "bound_templates": [], "templates": selected}])
        with Session(env["engine"]) as db:
            assert list(db.scalars(select(CompilationRow.payload).where(CompilationRow.kb_id == kb))) == old


def test_group_selection_preserves_order_and_tenant_boundary(raptor_storage: dict[str, Any]) -> None:
    from api.db.db_models import CompilationTemplateGroup

    tenant, a, b, shared, unique = (uuid4().hex for _ in range(5))
    first = {"id": shared, "name": "one", "kind": "list", "config": {}}
    second = {"id": unique, "name": "two", "kind": "set", "config": {}}
    field = "compilation_template_group_id"
    with Session(raptor_storage["engine"]) as db:
        db.add(CompilationTemplateGroup(id=a, tenant_id=tenant, name="First", scope="dataset", templates=[first]))
        db.add(CompilationTemplateGroup(id=b, tenant_id=tenant, name="Second", scope="dataset", templates=[second, first]))
        db.commit()
    with Session(raptor_storage["engine"]) as db:
        assert resolve_templates(db, tenant, {field: [f" {a} ", None, b, a]}) == [first, second]
        assert resolve_templates(db, tenant, {"ext": {field: [a, b]}}) == []
        assert resolve_templates(db, tenant, {field: [b, a]}) == [second, first]
        assert resolve_templates(db, tenant, {field: [], "ext": {field: b}}) == []
        assert resolve_templates(db, tenant, {"compilation_template_ids": [a]}) == []
        with pytest.raises(ValueError, match="Unknown compilation group"):
            resolve_templates(db, uuid4().hex, {field: a})


def test_pipeline_template_identity_catalogue_and_schema(raptor_storage: dict[str, Any]) -> None:
    from sqlalchemy import inspect
    from sqlalchemy.exc import IntegrityError

    engine = raptor_storage["engine"]
    table = CompilationTemplateGroup.__table__
    columns = {c["name"]: c for c in inspect(engine).get_columns(table.name, schema=table.schema)}
    assert str(columns["templates"]["type"]) == "JSONB" and not columns["templates"]["nullable"] and columns["templates"]["default"] is None
    tenant, other, group, first, second = (uuid4().hex for _ in range(5))
    templates = [
        {"id": first, "kind": "tree", "name": "Outline", "config": {"raptor": {"clustering_threshold": 0.0, "clustering_ratio": 1.0, "rechunk": True}}},
        {"id": second, "kind": "list", "name": "Items", "config": {}},
    ]
    with Session(engine) as db:
        with pytest.raises(IntegrityError):
            db.execute(table.insert().values(id=group, tenant_id=tenant, name="Missing", scope="file"))
            db.commit()
        db.rollback()
        db.add(CompilationTemplateGroup(id=group, tenant_id=tenant, name="Research", scope="file", templates=templates))
        db.add(CompilationTemplateGroup(id=uuid4().hex, tenant_id=other, name="Other", scope="file", templates=[templates[1]]))
        db.commit()
    table.create(bind=engine, checkfirst=True)
    with Session(engine) as db:
        assert db.get(CompilationTemplateGroup, group).templates == templates
        ordered = resolve_pipeline_templates(db, tenant, {"compilation_template_group_id": group})
        assert ordered == [{**item, "pipeline_origin_group": group} for item in templates]
        assert resolve_pipeline_templates(db, tenant, {"compilation_template_id": second}, lock=True) == ordered[1:]
        for spec in ({"compilation_template_id": first}, {"compilation_template_group_id": group}, {"builtin_compiler_id": group}):
            with pytest.raises(ValueError, match="unavailable"):
                resolve_pipeline_templates(db, other, spec)
        for item in builtin_templates():
            spec = {"builtin_compiler_id": item["id"]}
            built = resolve_pipeline_templates(db, tenant, spec)
            if item["kind"] == "wiki":
                assert built == []
            else:
                assert built == [{**item, "pipeline_origin_group": ""}]
                built[0]["config"].clear()
                assert resolve_pipeline_templates(db, other, spec)[0]["config"]
        db.add(CompilationTemplateGroup(id=uuid4().hex, tenant_id=tenant, name="Duplicate", scope="file", templates=[templates[1]]))
        db.commit()
        with pytest.raises(ValueError, match="unavailable"):
            resolve_pipeline_templates(db, tenant, {"compilation_template_id": second})
        db.get(CompilationTemplateGroup, group).templates = [templates[0], {**templates[1], "config": {"kind": "tree"}}]
        db.commit()
        with pytest.raises(ValueError, match="kind"):
            resolve_pipeline_templates(db, tenant, {"compilation_template_group_id": group})


@pytest.mark.parametrize("use_default", [True, False])
async def test_pipeline_tree_publication_preserves_siblings_and_retries_nav_conflict(raptor_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch, use_default: bool) -> None:
    from types import SimpleNamespace

    import xxhash

    from api.db.db_models import CompilationTemplateGroup
    from core.flow import pipeline as flow
    from core.flow.compiler import compiler
    from core.svr import knowledge_compilation as worker
    from core.svr import task_executor
    from core.utils.compilation_index import CompilationIndex

    env = raptor_storage
    tenant, kb, group, template, model_id = (uuid4().hex for _ in range(5))
    algorithm = Mock(wraps=worker.Raptor)
    monkeypatch.setattr(worker, "Raptor", algorithm)
    name = "tree_nav"
    docs = [uuid4().hex for _ in range(3)]
    chat = SimpleNamespace(max_length=8192, async_chat=AsyncMock(return_value="fruit"))
    monkeypatch.setattr(search, "index_name_one", lambda *args: env["collection"])
    for module in (task_executor, worker, tasks):
        monkeypatch.setattr(module, "has_canceled", lambda _: False)
    for layer in (flow, compiler, search):
        monkeypatch.setattr(layer, "db_connection", lambda: Session(env["engine"]))
    monkeypatch.setitem(vars(settings), "docStoreConn", env["store"])
    monkeypatch.setitem(vars(settings), "retriever", search.Dealer(env["store"]))

    async def bundle(owner: str, kind: str, ref: str, **kwargs: Any) -> Any:
        assert tenant == owner
        if kind == "embedding":
            assert ref == "dataset-vector"
            return Embedding()
        assert not use_default and ref == model_id
        return chat

    default_bundle = AsyncMock(return_value=chat)
    monkeypatch.setattr(worker, "build_default_bundle_async", default_bundle)
    monkeypatch.setattr(worker, "build_named_bundle_async", bundle)
    with Session(env["engine"]) as db:
        db.add(Knowledgebase(id=kb, name=name, tenant_id=tenant, created_by=tenant, embd_id="dataset-vector"))
        db.add(
            CompilationTemplateGroup(
                id=group,
                tenant_id=tenant,
                name="Trees",
                scope="file",
                templates=[{"name": "Tree", "id": template, "kind": "tree", "config": {} if use_default else {"raptor": {"clustering_threshold": 0, "clustering_ratio": 1}}}],
            )
        )
        for doc in docs:
            db.add(Document(id=doc, kb_id=kb, name=doc + ".txt", type="txt", parser_id="naive", parser_config={}, created_by=tenant))
        db.commit()

    def manifests() -> list[dict[str, Any]]:
        with Session(env["engine"]) as session:
            return list(session.scalars(select(CompilationRow.payload).where(CompilationRow.kb_id == kb)))

    async def compile_doc(doc: str, text: str, *extras: str) -> None:
        params = {**({} if use_default else {"llm_id": model_id}), "compilation_template_group_id": group, "outputs": {"chunks": {"type": "Array<Object>", "value": []}}}
        node = {"obj": {"component_name": "Compiler", "params": params}, "upstream": [], "downstream": []}
        canvas = flow.Pipeline({"components": {"Compiler:tree": node}}, tenant_id=tenant, doc_id=doc, language="en")
        component = canvas.get_component_obj("Compiler:tree")
        component.callback = Mock()
        texts = [text, *extras]
        result = await component.invoke(output_format="chunks", chunks=[{"text": t} for t in texts])
        expected = [{"id": xxhash.xxh64((t + doc).encode()).hexdigest(), "doc_id": doc, "text": t} for t in texts]
        assert result["chunks"] == expected
        assert list(canvas.compilation_templates) == [template]
        rows = [{"id": c["id"], "doc_id": doc, "kb_id": kb, "content_with_weight": c["text"], "available_int": 1, "q_2_vec": [0.0, 1.0], "extra": {}} for c in expected]
        # A concurrent unrelated chunk must never enter this node's tree.
        assert not env["store"].insert([*rows, {**rows[0], "id": uuid4().hex, "content_with_weight": "other"}], env["collection"], kb)
        task = {"id": uuid4().hex, "doc_id": doc, "tenant_id": tenant, "kb_id": kb, "language": "en"}
        with Session(env["engine"]) as db:
            db.add(Task(id=task["id"], doc_id=doc))
            db.commit()
            await task_executor._compile_document(db, task, env["collection"], pipeline_templates=list(canvas.compilation_templates.values()))
            db.get(Task, task["id"]).progress = 1
            db.commit()

    await compile_doc(docs[0], "apple")
    assert "clustering_method" not in algorithm.call_args.kwargs
    assert algorithm.call_args.kwargs["clustering_threshold"] == (0.3 if use_default else 0.0)
    assert algorithm.call_args.kwargs["clustering_ratio"] == (0.5 if use_default else 1.0)
    if use_default:
        default_bundle.assert_awaited_once()
        assert default_bundle.await_args.args == (tenant, "chat")
    else:
        default_bundle.assert_not_awaited()
    first = manifests()
    assert len(first) == 4
    (apple,) = [m for m in first if m["compile_kwd"] == "tree" and m["knowledge_graph_kwd"] == "entity"]
    assert apple["name_kwd"] == "apple" and apple["compilation_template_ids"] == [template]
    assert all("content_with_weight" not in m and "q_2_vec" not in m for m in first)
    publish = worker.publish

    def stale(db: Session, task: dict[str, Any], domain: str, rows: list[dict[str, Any]], sources: list[dict[str, Any]]) -> None:
        sources[0]["nav_snapshot"] = {}
        monkeypatch.setattr(worker, "publish", publish)
        publish(db, task, domain, rows, sources)

    monkeypatch.setattr(worker, "publish", stale)
    await compile_doc(docs[1], "pear")
    assert chat.async_chat.await_count == 2
    second = manifests()
    assert len(second) == 7
    assert sorted(m["knowledge_graph_kwd"] for m in second if m["compile_kwd"] == "tree") == ["entity", "entity", "graph", "graph"]
    index = CompilationIndex(tenant, kb, name)
    (apple_row,) = index.read([apple])
    assert apple_row["source_chunk_ids"] == [xxhash.xxh64(("apple" + docs[0]).encode()).hexdigest()]
    assert apple_row["q_2_vec"] == [0.0, 1.0]
    nav = [m for m in second if m["compile_kwd"] == "dataset_nav"]
    assert len(index.rank(nav, [0.0, 1.0], 5, 0.9)) == 3
    assert not index.rank(nav, [1.0, 0.0], 5, 0.9)
    rows = index.read(nav)
    (parent,) = [r for r in rows if r["type_kwd"] == "nav_cluster"]
    assert set(parent["doc_ids_kwd"]) == set(docs[:2])
    leaves = [r for r in rows if r["type_kwd"] == "nav_doc"]
    assert {r["parent_kwd"] for r in leaves} == {parent["name"]}
    assert {r["doc_id"] for r in leaves} == set(docs[:2])
    assert all(r["compilation_template_ids"] == [template] for r in leaves)
    raw = env["reader"].query(env["collection"], filter=f'kb_id == "{kb}" and compile_kwd == "dataset_nav"', output_fields=["parent_kwd", "q_2_vec"], consistency_level="Strong")
    assert len(raw) == 3 and {r["parent_kwd"] for r in raw} == {"root", parent["name"]}
    chat.async_chat.side_effect = RuntimeError("merge failure")
    with pytest.raises(RuntimeError, match="merge failure"):
        await compile_doc(docs[2], "melon")
    assert sorted(manifests(), key=lambda m: m["id"]) == sorted(second, key=lambda m: m["id"])
    with Session(env["engine"]) as db:
        retired = detach_compilation(db, tenant, kb, docs[0])
        assert len(retired) == 4
        db.commit()
        assert {m["doc_id"] for m in manifests()} == {docs[1]}
        restore_compilation(db, db.get(Knowledgebase, kb), docs[0], retired)
        db.commit()
    assert sorted(manifests(), key=lambda m: m["id"]) == sorted(second, key=lambda m: m["id"])

    # Regenerate only one document through Compiler with two identically named
    # leaves. Keep the sibling generation, not stale parts from the old tree.
    chat.async_chat.side_effect = None

    async def build_tree(inputs: list[tuple[str, Any, list[str]]], *args: Any, **kwargs: Any) -> dict[str, Any]:
        assert [row[0] for row in inputs] == ["citrus", "citrus fruits"]
        assert all(row[1].tolist() == [0.0, 1.0] for row in inputs)
        return {"title": "Fruit", "children": [{"title": "Lemon", "source_chunk_ids": row[2]} for row in inputs]}

    with monkeypatch.context() as patch:
        patch.setattr(worker, "Raptor", Mock(return_value=build_tree))
        await compile_doc(docs[0], "citrus", "citrus fruits")
    latest = manifests()
    sibling = [m for m in latest if m["doc_id"] == docs[1] and m["compile_kwd"] == "tree"]
    assert sorted(sibling, key=lambda m: m["id"]) == sorted([m for m in second if m["doc_id"] == docs[1] and m["compile_kwd"] == "tree"], key=lambda m: m["id"])
    changed = [m for m in latest if m["doc_id"] == docs[0] and m["compile_kwd"] == "tree"]
    assert len(changed) == 6 and all(m["compilation_template_ids"] == [template] for m in changed)
    details = index.read([m for m in changed if m["knowledge_graph_kwd"] != "graph"])
    assert len(details) == 5 and all(r["q_2_vec"] == [0.0, 1.0] for r in details)
    assert {(r["from_entity_kwd"], r["to_entity_kwd"]) for r in details if r["knowledge_graph_kwd"] == "relation"} == {("Fruit", "Lemon"), ("Fruit", "Lemon (2)")}
    assert {r["name_kwd"]: r["source_chunk_ids"] for r in details if r.get("name_kwd", "").startswith("lemon")} == {
        title: [xxhash.xxh64((value + docs[0]).encode()).hexdigest()] for title, value in [("lemon", "citrus"), ("lemon (2)", "citrus fruits")]
    }
    raw_parts = env["reader"].query(env["collection"], filter=f'kb_id == "{kb}" and compile_kwd == "tree"', output_fields=["pk"], consistency_level="Strong")
    assert {r["pk"] for r in raw_parts} == {part for m in [*changed, *sibling] for part in m["parts"]}
    with pytest.raises(KeyError):
        index.read([apple])


@pytest.mark.parametrize("replace_before_rank", [True, False])
def test_parallel_native_search_survives_published_generation_retirement(raptor_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch, replace_before_rank: bool) -> None:
    from concurrent.futures import Future, ThreadPoolExecutor
    from threading import Event

    from common.doc_store.doc_store_base import MatchDenseExpr, OrderByExpr
    from core.utils.compilation_index import CompilationIndex
    from core.utils.compilation_store import CompilationStore

    env = raptor_storage
    tenant, kb, doc, task, row = (uuid4().hex for _ in range(5))
    monkeypatch.setattr(tasks, "has_canceled", lambda _: False)
    monkeypatch.setattr(search, "index_name_one", lambda *args: env["collection"])
    monkeypatch.setitem(vars(settings), "docStoreConn", env["store"])
    with Session(env["engine"]) as db:
        db.add(Knowledgebase(id=kb, name="rank", tenant_id=tenant, created_by=tenant, embd_id="controlled"))
        db.add(Document(id=doc, kb_id=kb, name="input.txt", type="txt", parser_id="naive", parser_config={}, created_by=tenant))
        db.add(Task(id=task, doc_id=doc))
        db.commit()

    def publish(title: str) -> list[dict[str, Any]]:
        record = {"id": row, "doc_id": doc, "compile_kwd": "timeline", "content_with_weight": title, "q_2_vec": [1.0, 0.0]}
        with Session(env["engine"]) as db:
            tasks.publish(db, {"id": task, "tenant_id": tenant, "kb_id": kb, "doc_id": doc}, "structure", [record], [{"id": doc, "templates": []}])
        with Session(env["engine"]) as db:
            return list(db.scalars(select(CompilationRow.payload).where(CompilationRow.kb_id == kb)))

    old = publish("old")
    index = CompilationIndex(tenant, kb, "rank")
    workspace = CompilationStore(tenant, kb, [], index.read(old), index=index)
    matcher = MatchDenseExpr("q_2_vec", [1.0, 0.0], "float", "cosine", 1, {"similarity": 0.9})
    ready, release, stop, leaving, closed = (Event() for _ in range(5))
    rank = index.rank
    addresses: list[str] = []
    readers: list[Future[Any]] = []

    def paused(manifests: list[dict[str, Any]], *args: Any) -> Any:
        addresses.append(manifests[0]["parts"][0])
        if len(addresses) == 1:
            ready.set()
            assert release.wait(20)
        return rank(manifests, *args)

    def query() -> list[dict[str, Any]]:
        return workspace.search([], [], {"compile_kwd": ["timeline"]}, [matcher], OrderByExpr(), 0, 1, kb, [kb])

    def own() -> None:
        with workspace.activate():
            readers.append(pool.submit(query))
            assert stop.wait(20)
            leaving.set()
        closed.set()

    monkeypatch.setattr(index, "rank", paused)
    if replace_before_rank:
        new = publish("new")
    with ThreadPoolExecutor(max_workers=3) as pool:
        owner = pool.submit(own)
        try:
            assert ready.wait(10)
            if not replace_before_rank:
                new = publish("new")
            assert not rank(old, [1.0, 0.0], 1)
            with pytest.raises(KeyError):
                index.read(old)
            assert index.read(new)[0]["content_with_weight"] == "new"
            assert pool.submit(query).result(timeout=5)[0]["content_with_weight"] == "old"
            assert addresses[0] == addresses[1] and addresses[0] not in old[0]["parts"]
            workspace.insert([{**workspace.rows[row], "content_with_weight": "changed"}], kb, kb)
            assert pool.submit(query).result(timeout=5)[0]["content_with_weight"] == "changed"
            assert addresses[2] != addresses[0]
            stop.set()
            assert leaving.wait(5) and not closed.wait(0.1)
        finally:
            stop.set()
            release.set()
        assert readers[0].result(timeout=5)[0]["content_with_weight"] == "old"
        owner.result(timeout=5)
        assert closed.is_set()
    physical = env["reader"].query(env["collection"], filter=f'kb_id == "{kb}"', output_fields=["pk"], consistency_level="Strong")
    assert {r["pk"] for r in physical} == set(new[0]["parts"])


async def test_worker_merges_across_flushes_and_preserves_publication_on_failed_read(raptor_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from api.db.db_models import CompilationTemplateGroup
    from core.advanced_rag.knowlege_compile import runner, structure
    from core.svr import knowledge_compilation as worker
    from core.svr import task_executor
    from core.utils.compilation_index import CompilationIndex

    env = raptor_storage
    tenant, kb, doc, group, template = (uuid4().hex for _ in range(5))
    config = {"compilation_template_group_id": [group]}
    monkeypatch.setattr(tasks, "has_canceled", lambda _: False)
    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    monkeypatch.setattr(task_executor, "has_canceled", lambda _: False)
    monkeypatch.setattr(search, "index_name_one", lambda *args: env["collection"])
    monkeypatch.setattr(search, "db_connection", lambda: Session(env["engine"]))
    monkeypatch.setitem(vars(settings), "docStoreConn", env["store"])
    monkeypatch.setitem(vars(settings), "retriever", search.Dealer(env["store"]))
    monkeypatch.setattr(worker, "build_named_bundle_async", AsyncMock(return_value=Embedding()))
    monkeypatch.setattr(worker, "build_default_bundle_async", AsyncMock(return_value=SimpleNamespace(max_length=8192)))
    monkeypatch.setattr(runner, "DOC_STRUCTURE_MERGE_MAX_DOCS", 1)

    async def extract(text: str, *_: Any) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
        assert text.startswith("[CHUNK_ID: ") and text.endswith("[END_CHUNK]")
        return [{"name": text.splitlines()[1]}], []

    monkeypatch.setattr(structure, "_struct_extract_hypergraph", extract)
    judge = AsyncMock(return_value={"duplicated": True, "merged": {"name": "Mars"}})
    monkeypatch.setattr(structure, "gen_json", judge)
    with Session(env["engine"]) as db:
        db.add(Knowledgebase(id=kb, name="planets", tenant_id=tenant, created_by=tenant, embd_id="controlled"))
        db.add(
            CompilationTemplateGroup(
                id=group, name="Planets", tenant_id=tenant, scope="dataset", templates=[{"id": template, "name": "Names", "kind": "knowledge_graph", "config": {"kind": "knowledge_graph"}}]
            )
        )
        db.add(Document(id=doc, kb_id=kb, name="planets.txt", parser_id="naive", type="txt", created_by=tenant, parser_config=config))
        db.commit()
    ids = [uuid4().hex for _ in range(3)]
    sources = [
        {"id": identity, "doc_id": doc, "kb_id": kb, "available_int": 1, "content_with_weight": f"Mars {i}\n" + "Planet " * 1200, "q_2_vec": [1.0, 0.0], "extra": {}} for i, identity in enumerate(ids)
    ]
    assert not env["store"].insert(sources, env["collection"], kb)
    source_order = [row["id"] for row in worker.load_chunks(tenant, kb, doc)]

    async def compile_document(task_id: str) -> None:
        with Session(env["engine"]) as db:
            db.add(Task(id=task_id, doc_id=doc))
            db.commit()
            task = {"id": task_id, "tenant_id": tenant, "kb_id": kb, "doc_id": doc, "parser_config": config, "language": "en"}
            await task_executor._compile_document(db, task, env["collection"])
            db.get(Task, task_id).progress = 1
            db.commit()

    def snapshot() -> tuple[list[dict[str, Any]], set[str]]:
        with Session(env["engine"]) as db:
            live = list(db.scalars(select(CompilationRow.payload).where(CompilationRow.kb_id == kb).order_by(CompilationRow.id)))
        physical = env["reader"].query(env["collection"], filter=f'kb_id == "{kb}"', output_fields=["pk"], consistency_level="Strong")
        return live, {r["pk"] for r in physical}

    first = uuid4().hex
    await compile_document(first)
    with Session(env["engine"]) as db:
        message = db.get(Task, first).progress_msg
        assert all(f"Compiling structure batch {i} " in message for i in range(1, 4))
    live, physical = snapshot()
    assert judge.await_count == 2 and physical == {*ids, *(part for row in live for part in row["parts"])}
    index = CompilationIndex(tenant, kb, "planets")
    (item,) = index.read(index.rank(live, [0.0, 1.0], 4, 0.99))
    assert item["source_chunk_ids"] == source_order and set(source_order) == set(ids)
    assert item["compilation_template_ids"] == [template] and item["template_name"] == "Names"
    assert [r["id"] for r in worker.load_chunks(tenant, kb, doc)] == source_order

    original = CompilationIndex.rank

    def unavailable(self: CompilationIndex, manifests: list[dict[str, Any]], *args: Any) -> list[dict[str, Any]]:
        if manifests:
            raise RuntimeError("Controlled ranking failure")
        return original(self, manifests, *args)

    with monkeypatch.context() as patch:
        patch.setattr(CompilationIndex, "rank", unavailable)
        with pytest.raises(RuntimeError, match="Controlled ranking failure"):
            await compile_document(uuid4().hex)
    assert snapshot() == (live, physical)
    assert index.read(index.rank(live, [0.0, 1.0], 4, 0.99)) == [item]


@pytest.mark.parametrize("pipeline", [False, True])
async def test_structure_graph_uses_saved_names_and_prunes_only_completed_timelines(raptor_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch, pipeline: bool) -> None:
    import json
    from types import SimpleNamespace

    from sqlalchemy import event

    from api.db.db_models import CompilationTemplateGroup
    from core.advanced_rag.knowlege_compile import runner, structure
    from core.flow import pipeline as flow
    from core.flow.compiler import compiler
    from core.svr import knowledge_compilation as worker
    from core.svr import task_executor
    from core.utils.compilation_index import CompilationIndex

    env = raptor_storage
    owner, kb, doc, member, foreign, model = (uuid4().hex for _ in range(6))
    actor = [owner]
    name = "published_graph"
    kinds = ["timeline", "knowledge_graph", "page_index", "timeline"]
    titles = ["Events", "Topics", "Contents", "Unconnected"]
    chat_models = []

    async def new_chat(*args: Any, **kwargs: Any) -> Any:
        model = SimpleNamespace(max_length=8192)
        chat_models.append(model)
        return model

    async def bundle(tenant: str, kind: str, ref: str, **kwargs: Any) -> Any:
        assert tenant == owner
        if kind == "embedding":
            return Embedding()
        assert ref == model
        return await new_chat()

    async def extract(text: str, config: dict[str, Any], *_: Any) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
        if config.get("kind") == "page_index":
            prompt, _ = structure._struct_hypergraph_prompts(config, "en")
            assert "no direct body" in prompt and "50–100 English words" in prompt and "80–180 Chinese characters" in prompt
            assert f"[CHUNK_ID: {chunk}]" in text and f"[CHUNK_ID: {caption}]" in text
            return [{"name": "isolated", "description": "A precedes B.", "aliases": ["index-topic"], "source_chunk_ids": [chunk, foreign, chunk]}], []
        if config["global_rules"] == "Events":
            return [{"name": n} for n in ("A", "B", "isolated")], [{"source": "A", "target": "B", "type": "before"}]
        return [{"name": "isolated"}], []

    for layer in (tasks, worker, task_executor):
        monkeypatch.setattr(layer, "has_canceled", lambda _: False)
    for layer in (flow, compiler, search):
        monkeypatch.setattr(layer, "db_connection", lambda: Session(env["engine"]))
    monkeypatch.setattr(search, "index_name_one", lambda *args: env["collection"])
    monkeypatch.setitem(vars(settings), "docStoreConn", env["store"])
    monkeypatch.setitem(vars(settings), "retriever", search.Dealer(env["store"]))
    monkeypatch.setattr(worker, "build_named_bundle_async", bundle)
    monkeypatch.setattr(worker, "build_default_bundle_async", new_chat)
    update_nav = AsyncMock(wraps=worker.dataset_nav.upsert_dataset_nav_doc)
    monkeypatch.setattr(worker.dataset_nav, "upsert_dataset_nav_doc", update_nav)
    monkeypatch.setattr(runner, "DOC_STRUCTURE_MERGE_MAX_DOCS", 1)
    monkeypatch.setattr(structure, "_struct_extract_hypergraph", extract)
    monkeypatch.setattr(structure, "gen_json", AsyncMock(return_value={"duplicated": False}))

    app = FastAPI()
    for router in (compilation_api.router, compilation_template_api.router):
        app.include_router(router, prefix="/api/v1")
    engine = create_async_engine(env["engine"].url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    lookups: list[str] = []

    def inspect_sql(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool) -> None:
        if "t_ai_compilation_template_groups" in statement:
            lookups.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", inspect_sql)

    async def session() -> AsyncIterator[AsyncSession]:
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_async_db] = session
    app.dependency_overrides[async_current_tenant_id] = lambda: actor[0]
    groups = "/api/v1/compilation-template-groups"
    path = f"/api/v1/datasets/{kb}/documents/{doc}/structure/graph"
    children = [{"name": title, "kind": kind, "config": {"global_rules": title}} for title, kind in zip(titles, kinds, strict=True)]
    index = CompilationIndex(owner, kb, name)

    def snapshot() -> tuple[list[dict[str, Any]], set[str]]:
        with Session(env["engine"]) as reader:
            manifests = list(reader.scalars(select(CompilationRow.payload).where(CompilationRow.kb_id == kb).order_by(CompilationRow.id)))
        physical = env["reader"].query(env["collection"], filter=f'kb_id == "{kb}"', output_fields=["pk"], consistency_level="Strong")
        return manifests, {row["pk"] for row in physical}

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            builtins = (await client.get("/api/v1/compilation-templates/builtins")).json()["data"]
            children[2]["config"] = next(item["config"] for item in builtins if item["id"] == "page_index")
            assert "source-grounded" in children[2]["config"]["entity"]["description"]
            assert [f["type"] for f in children[2]["config"]["entity"]["fields"]] == ["title", "fact", "conclusion"]
            created = (await client.post(groups, json={"name": "Publication", "templates": children})).json()["data"]
            group_id = created["id"]
            keys = [row["id"] for row in created["templates"]]
            persisted = (await client.get(f"{groups}/{group_id}")).json()["data"]["templates"]
            assert persisted == created["templates"] and persisted[2]["config"]["entity"] == children[2]["config"]["entity"]
            config = {} if pipeline else {"compilation_template_group_id": [group_id]}
            with Session(env["engine"]) as db:
                db.add(Knowledgebase(id=kb, name=name, permission="team", tenant_id=owner, created_by=owner, embd_id="controlled"))
                for user, role in ((owner, "owner"), (member, "normal")):
                    db.add(UserTenant(id=uuid4().hex, user_id=user, tenant_id=owner, role=role, invited_by=owner))
                db.add(Document(id=doc, kb_id=kb, name="events.txt", type="txt", parser_id="naive", parser_config=config, created_by=owner))
                db.add(CompilationTemplateGroup(id=uuid4().hex, tenant_id=foreign, name="Unrelated", scope="file", templates=[{"id": keys[0], "name": "Private", "kind": "timeline"}]))
                db.commit()

            chunk, text = uuid4().hex, "A precedes B."
            caption, label = uuid4().hex, "An unrelated illustration."
            selected = []
            if pipeline:
                params = {"llm_id": model, "compilation_template_group_id": group_id, "outputs": {"chunks": {"type": "Array<Object>", "value": []}}}
                node = {"obj": {"component_name": "Compiler", "params": params}, "upstream": [], "downstream": []}
                canvas = flow.Pipeline({"components": {"Compiler:events": node}}, tenant_id=owner, doc_id=doc, language="en")
                component = canvas.get_component_obj("Compiler:events")
                component.callback = Mock()
                result = await component.invoke(chunks=[{"text": text}, {"text": label}])
                chunk, caption = [item["id"] for item in result["chunks"]]
                selected = list(canvas.compilation_templates.values())
                assert [row["id"] for row in selected] == keys
            row = {"id": chunk, "doc_id": doc, "kb_id": kb, "content_with_weight": text, "available_int": 1, "q_2_vec": [1.0, 0.0], "extra": {}}
            assert not env["store"].insert([row, {**row, "id": caption, "content_with_weight": label}], env["collection"], kb)

            async def publish() -> None:
                task = {"id": uuid4().hex, "doc_id": doc, "tenant_id": owner, "kb_id": kb, "language": "en", "parser_config": config}
                with Session(env["engine"]) as db:
                    db.add(Task(id=task["id"], doc_id=doc))
                    db.commit()
                    await task_executor._compile_document(db, task, env["collection"], pipeline_templates=selected)
                    db.get(Task, task["id"]).progress = 1
                    db.commit()

            await publish()
            update_nav.assert_awaited_once()
            assert update_nav.await_args.args[-1] is chat_models[2]
            manifests, physical = snapshot()
            (leaf,) = [item for item in index.read(manifests) if item.get("type_kwd") == "nav_doc"]
            assert leaf["compilation_template_ids"] == [keys[2]]
            assert physical == {chunk, caption, *(part for item in manifests for part in item["parts"])}
            assert {r["compile_kwd"] for r in manifests} == {"hypergraph", "timeline", "page_index", "dataset_nav"}
            nav = (await client.get(f"/api/v1/datasets/{kb}/navigation")).json()["data"]
            assert nav["doc_count"] == 1
            nodes = nav["items"]
            while nodes and nodes[0]["type"] == "cluster":
                assert len(nodes) == 1 and nodes[0]["has_children"]
                nodes = (await client.get(f"/api/v1/datasets/{kb}/navigation/{nodes[0]['name']}/children")).json()["data"]["items"]
            assert len(nodes) == 1 and nodes[0]["description"] == "isolated: A precedes B."
            assert nodes[0]["name"] == "events.txt"
            entities = [r for r in index.read(manifests) if r["knowledge_graph_kwd"] == "entity" and r["compile_kwd"] != "dataset_nav"]
            (contents,) = [r for r in entities if r["compile_kwd"] == "page_index"]
            assert contents["source_chunk_ids"] == [chunk] and foreign not in str(contents)
            assert sorted((r["compile_kwd"], json.loads(r["content_with_weight"])["name"]) for r in entities) == [
                ("hypergraph", "isolated"),
                ("page_index", "isolated"),
                ("timeline", "A"),
                ("timeline", "B"),
            ]
            failure = RuntimeError("controlled cleanup") if pipeline else TaskCanceledException("cancelled")
            with monkeypatch.context() as patch:
                failed_cleanup = AsyncMock(side_effect=failure)
                patch.setattr(structure, "cleanup_timeline_isolated_entities", failed_cleanup)
                with pytest.raises(type(failure), match=str(failure)):
                    await publish()
                failed_cleanup.assert_awaited_once_with(owner, kb, doc, compilation_template_id=keys[0])
            assert snapshot() == (manifests, physical)

            changed = [{**child, "id": key, "name": child["name"] + " updated"} for child, key in zip(children, keys, strict=True)]
            assert (await client.put(f"{groups}/{group_id}", json={"templates": changed})).json()["code"] == 0
            lookups.clear()
            actor[0] = member
            graphs = (await client.get(path)).json()["data"]["templates"]
            assert len(lookups) == 1
            assert [g["template_id"] for g in graphs] == keys
            assert [g["template_name"] for g in graphs] == [item["name"] for item in changed]
            assert [g["kind"] for g in graphs] == kinds
            assert {node["name"] for node in graphs[0]["entities"]} == {"A", "B"}
            assert graphs[0]["relations"] == [{"from": "A", "to": "B", "type": "before"}]
            assert graphs[2]["entities"][0]["description"] == "A precedes B."
            assert graphs[2]["entities"][0]["source_chunk_ids"] == [chunk]
            assert graphs[3]["entities"] == graphs[3]["relations"] == []
            assert (await client.get(path.replace(doc, foreign))).json()["code"] != 0
            actor[0] = foreign
            assert (await client.get(path)).json()["code"] != 0
            assert len(lookups) == 1
            actor[0] = member
            (page_result,) = (await client.get(path, params={"keywords": "INDEX-TOPIC"})).json()["data"]["templates"]
            assert page_result["template_id"] == keys[2]
            assert page_result["entities"][0]["description"] == "A precedes B."
            assert page_result["entities"][0]["source_chunk_ids"] == [chunk]
            (timeline,) = (await client.get(path, params={"keywords": " A "})).json()["data"]["templates"]
            assert timeline["template_id"] == keys[0] and timeline["relations"] == graphs[0]["relations"]

            # Published names remain available when a child is no longer configured.
            actor[0] = owner
            assert (await client.put(f"{groups}/{group_id}", json={"templates": changed[1:]})).json()["code"] == 0
            remaining = (await client.get(path)).json()["data"]["templates"]
            assert remaining[0]["template_name"] == "Events"
            assert [row["template_name"] for row in remaining[1:]] == [item["name"] for item in changed[1:]]
            assert snapshot() == (manifests, physical)
    finally:
        await engine.dispose()


def test_wiki_sources_are_scoped_batched_and_rechecked_at_publish(raptor_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy import event

    from api.db.db_models import CompilationTemplateGroup, UserCanvas
    from api.db.services.wiki_sources import bindings
    from common.exceptions import TaskCanceledException

    tenant, kb_id, group, other, pipeline, foreign = (uuid4().hex for _ in range(6))
    queue = Mock(return_value=True)
    monkeypatch.setattr(tasks.REDIS_CONN, "queue_product", queue)
    monkeypatch.setattr(tasks, "has_canceled", lambda _: False)
    template = {"id": uuid4().hex, "kind": "wiki", "name": "Waves", "config": {}}
    dsl = {"components": {"Compiler:main": {"obj": {"component_name": "Compiler", "params": {"compilation_template_group_id": group}}}}}
    with Session(raptor_storage["engine"]) as db:
        kb = Knowledgebase(id=kb_id, tenant_id=tenant, created_by=tenant, name="Tides", pipeline_id=pipeline, embd_id="controlled")
        db.add_all(
            [
                kb,
                UserTenant(id=uuid4().hex, user_id=tenant, tenant_id=tenant, role="owner", invited_by=tenant),
                CompilationTemplateGroup(id=group, tenant_id=tenant, scope="dataset", templates=[template], name="Wiki"),
                UserCanvas(id=pipeline, user_id=tenant, title="flow", canvas_category="dataflow_canvas", dsl=dsl),
                UserCanvas(id=foreign, user_id=other, title="flow", canvas_category="dataflow_canvas", dsl=dsl),
            ]
        )
        docs = []
        for flow, config, run, status in [
            (None, {}, "3", "1"),
            (pipeline, {"compilation_template_group_id": group}, "3", "1"),
            (pipeline, {"Compiler:main": {"compilation_template_group_ids": []}}, "3", "1"),
            ("", {}, "3", "1"),
            (pipeline, {}, "3", "0"),
            (pipeline, {}, "1", "1"),
            (foreign, {}, "3", "1"),
            ("", {"compilation_template_group_id": "missing"}, "3", "1"),
        ]:
            docs.append(Document(id=uuid4().hex, kb_id=kb_id, name="wave.txt", type="txt", parser_id="naive", parser_config=config, pipeline_id=flow, created_by=tenant, run=run, status=status))
        db.add_all(docs)
        db.flush()
        calls = []

        def capture(*args: Any) -> None:
            calls.append(args[2])

        connection = db.connection()
        event.listen(connection, "before_cursor_execute", capture)
        try:
            selected = bindings(db, kb, docs, user=tenant)
            assert list(selected) == [docs[0].id, docs[1].id]
            assert len(calls) == 2
        finally:
            event.remove(connection, "before_cursor_execute", capture)
        assert list(bindings(db, kb, docs, user=other)) == [docs[1].id]
        topic = uuid4().hex
        db.add(CompilationTemplateGroup(id=topic, tenant_id=tenant, scope="dataset", templates=[{**template, "id": uuid4().hex, "config": {"mode": "topic"}}], name="Topics"))
        docs[1].parser_config = {"compilation_template_group_id": topic}
        db.commit()
        before = set(db.scalars(select(Task.id)))
        assert tasks.queue_compilation(db, kb, tenant, "wiki") == (False, "All documents in a Wiki must use the same mode")
        assert kb.wiki_task_id is None and set(db.scalars(select(Task.id))) == before
        queue.assert_not_called()
        docs[1].parser_config = {"compilation_template_group_id": group}
        db.commit()
        ok, receipt = tasks.queue_compilation(db, kb, tenant, "wiki")
        assert ok and set(queue.call_args.kwargs["message"]["doc_ids"]) == set(selected)
        db.get(UserCanvas, pipeline).dsl = {"components": {}}
        db.commit()
        with pytest.raises(TaskCanceledException):
            tasks.publish(db, {"id": receipt["task_id"], "kb_id": kb_id, "tenant_id": tenant}, "wiki", [{"id": "not-published"}], [{"id": doc_id, "templates": [template]} for doc_id in selected])
        assert not db.scalar(select(CompilationRow.id).where(CompilationRow.kb_id == kb_id))
