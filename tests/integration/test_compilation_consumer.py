"""Pinned Web -> authenticated scratch HTTP -> PostgreSQL + live Milvus."""

import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, CompilationTemplateGroup, CompilationVersion, Knowledgebase, Task, UserTenant
from api.db.joint_services import tenant_model_service
from core.utils.compilation_index import CompilationIndex
from tests.support.compiled_skills import compiled_skills as compiled_skills
from tests.support.compiled_skills import published_skills, skill_parts
from tests.support.dataset_search_http import request
from tests.support.dataset_search_http import search_api as search_api
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api
from tests.support.web_consumer import tsx_runner


def test_wiki_topics_count_published_articles_before_pagination(search_api: dict[str, Any]) -> None:
    env = search_api
    kb, owner = env["dataset"], env["owners"][0]
    added: list[str] = []

    def add(topic: str | None, page_type: str, *, kind: str = "wiki_page", tenant: str = owner, domain: str = "wiki", title: str = "") -> None:
        row_id = uuid4().hex
        added.append(row_id)
        db.add(
            CompilationRow(
                id=row_id,
                kb_id=kb,
                tenant_id=tenant,
                doc_id=kb,
                kind=kind,
                domain=domain,
                payload={"topic_kwd": topic, "page_type_kwd": page_type, "title_kwd": title, "slug_kwd": "topic/" + title if title else ""},
            )
        )

    def topics(page: int) -> dict[str, Any]:
        response = request(env, "GET", "/artifacts/topics", params={"page": page, "page_size": 1})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    with Session(env["engine"]) as db:
        try:
            add("empty", "topic", kind="wiki_page_topic", title="legacy")
            add("empty", "topic", title="Landing")
            add("empty", "entity", tenant=env["owners"][1])
            add("empty", "entity", domain="structure")
            add(None, "concept")
            add(" ", "concept")
            db.commit()
            assert topics(1) == {"total": 0, "items": []}
            add("Orchard", "topic", title="Fruit")
            add("Orchard", "topic", title="Fruit")
            add("Orchard", "concept")
            add("Orchard", "entity")
            add("boats", "entity")
            add("zebra", "concept")
            add("zebra", "topic", title="Apple")
            db.commit()
            assert topics(1) == {"total": 3, "items": [{"topic": "Orchard", "title": "Fruit", "slug": "Fruit", "page_count": 2}]}
            assert topics(2) == {"total": 3, "items": [{"topic": "zebra", "title": "Apple", "slug": "Apple", "page_count": 1}]}
            assert topics(3) == {"total": 3, "items": [{"topic": "boats", "title": "boats", "slug": "boats", "page_count": 1}]}
            assert topics(4) == {"total": 3, "items": []}
            assert request({**env, "dataset": env["foreign"]}, "GET", "/artifacts/topics").status_code in (403, 404)
        finally:
            db.rollback()
            db.execute(delete(CompilationRow).where(CompilationRow.kb_id == kb, CompilationRow.id.in_(added)))
            db.commit()


@pytest.mark.external_consumer
def test_web_compilation_search_and_versioned_edit(search_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = search_api
    kb, owner = env["dataset"], env["owners"][0]
    root = Path(os.environ["WEB_DATASET_CHECKOUT"])
    index = CompilationIndex(owner, kb, "search_" + kb)
    page = uuid4().hex
    label = "skill-00-apple"
    tree = [{"skill_kwd": label, "md_with_weight": "Apple", "children_kwd": []}]
    inputs = [
        {
            "id": page,
            "compile_kwd": "wiki_page",
            "title_kwd": "Apple",
            "page_type_kwd": "topic",
            "slug_kwd": "topic/apple",
            "topic_kwd": "Solar System",
            "content_with_weight": "## Apple\n\nOld body",
            "source_doc_ids": [env["doc"]],
            "outlinks_int": 0,
            "q_768_vec": [1.0] * 768,
        },
        {
            "id": uuid4().hex,
            "compile_kwd": "dataset_nav",
            "type_kwd": "nav_cluster",
            "name": "navc_apple",
            "parent_kwd": "root",
            "depth_int": 0,
            "doc_ids_kwd": [env["doc"]],
            "content_with_weight": json.dumps({"description": "Orchard"}),
        },
        {
            "id": uuid4().hex,
            "compile_kwd": "dataset_nav",
            "type_kwd": "nav_doc",
            "doc_id": env["doc"],
            "parent_kwd": "navc_apple",
            "depth_int": 1,
            "content_with_weight": json.dumps({"description": "Apple trees"}),
        },
        {"id": uuid4().hex, "compile_kwd": "skill", "skill_kwd": label, "md_with_weight": "## Apple", "children_kwd": [], "depth_int": 0, "source_doc_ids": [env["doc"]]},
        {"id": uuid4().hex, "compile_kwd": "skill_all", "skill_with_weight": json.dumps(tree)},
        {"id": uuid4().hex, "compile_kwd": "wiki_page_topic", "topic_kwd": "Solar System", "slug_kwd": "topic/solar-system", "title_kwd": "Solar System", "content_with_weight": "Solar System"},
    ]

    for page_type in ("concept", "entity"):
        links = ["entity/earth"] if page_type == "concept" else []
        inputs.append(
            {
                "id": uuid4().hex,
                "compile_kwd": "wiki_page",
                "title_kwd": page_type.title(),
                "page_type_kwd": page_type,
                "slug_kwd": page_type + "/earth",
                "topic_kwd": "Solar System",
                "content_with_weight": "Earth [[entity/earth]]" if links else "Earth",
                "outlinks_kwd": links,
                "outlinks_int": len(links),
                "source_doc_ids": [env["doc"]],
            }
        )

    class Embedding:
        def encode_queries(self, text: str) -> tuple[list[float], int]:
            return [1.0] * 768, 1

        def encode(self, texts: list[str]) -> tuple[list[list[float]], int]:
            return [[-1.0] * 768 for _ in texts], 1

    async def model(*args: Any, **kwargs: Any) -> Embedding:
        return Embedding()

    monkeypatch.setattr(tenant_model_service, "build_named_bundle_async", model)
    inputs.append(
        {
            "id": uuid4().hex,
            "compile_kwd": "essence",
            "title_kwd": "Summary",
            "doc_id": env["doc"],
            "source_chunk_ids": ["session-source"],
            "content_with_weight": "Discussion. " * 410 + "End of synopsis",
            "q_768_vec": [1.0] * 384 + [0.0] * 384,
        }
    )
    group_ids = [uuid4().hex for _ in range(101)]
    manifests = index.write([{"kb_id": kb, "doc_id": kb, **r} for r in inputs])
    try:
        with Session(env["engine"]) as db:
            for key in group_ids:
                db.add(CompilationTemplateGroup(id=key, tenant_id=owner, name=key, scope="file", templates=[]))
            for m in manifests:
                domain = "structure" if m["compile_kwd"] in {"essence", "dataset_nav"} else "skill" if m["compile_kwd"].startswith("skill") else "wiki"
                db.add(CompilationRow(id=m["id"], kb_id=kb, tenant_id=owner, doc_id=m["doc_id"], kind=m["compile_kwd"], domain=domain, payload=m))
            db.commit()
        with Session(env["engine"]) as reader:
            pages = list(reader.scalars(select(CompilationRow.payload).where(CompilationRow.kb_id == kb, CompilationRow.kind == "wiki_page")))
        stored = {row["slug_kwd"]: row for row in index.read(pages)}
        assert set(stored) == {"topic/apple", "concept/earth", "entity/earth"}
        assert stored["concept/earth"]["content_with_weight"] == "Earth [[entity/earth]]"
        assert stored["concept/earth"]["outlinks_kwd"] == ["entity/earth"]
        assert stored["entity/earth"]["outlinks_kwd"] == []
        response = request(env, "GET", "/artifacts/graph")
        assert response.status_code == 200, response.text
        graph = response.json()["data"]
        # Only endpoints of a real published edge appear. The isolated topic is still editable.
        assert sorted((entity["type"], entity["slug"]) for entity in graph["entities"]) == [("concept", "earth"), ("entity", "earth")]
        assert graph["relations"] == [{"from_type": "concept", "from": "earth", "to_type": "entity", "to": "earth"}]
        result = subprocess.run(
            [str(tsx_runner(root)), "--tsconfig", str(root / "tsconfig.app.json"), str(root / "scripts/verify-knowledge-compilation.ts")],
            cwd=root,
            timeout=90,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "DATASET_ACCEPTANCE_BASE": env["base"],
                "DATASET_ACCEPTANCE_TOKEN": env["jwt"],
                "DATASET_ACCEPTANCE_IDS": json.dumps([kb, env["foreign"]]),
                "DATASET_ACCEPTANCE_DOC": env["doc"],
                "DATASET_ACCEPTANCE_TOPIC": "Solar System",
                "COMPILATION_ACCEPTANCE_GROUPS": json.dumps(group_ids),
            },
        )
        assert result.returncode == 0, (result.stdout + result.stderr).replace(env["jwt"], "[redacted]")
        assert "compilation Web acceptance" in result.stdout
        with Session(env["engine"]) as db:
            updated = db.scalar(select(CompilationRow.payload).where(CompilationRow.id == page))
            assert updated and "content_with_weight" not in updated and "q_768_vec" not in updated
            version = db.scalar(select(CompilationVersion).where(CompilationVersion.file_id == page))
            assert version and version.snapshot["content_after"] == "## Apple\n\nFresh body"
        assert not index.rank(manifests, [1.0] * 768, 1, 0.9)
        assert index.rank(manifests, [1.0] * 768, 1)[0]["id"] == inputs[-1]["id"]
        assert index.rank([updated], [-1.0] * 768, 1, 0.9)[0]["id"] == page
        physical = env["reader"].query(index.collection, filter=index_filter(updated["parts"]), output_fields=["compile_kwd", "q_768_vec"], consistency_level="Strong")
        assert physical[0]["compile_kwd"] == "wiki_page" and list(physical[0]["q_768_vec"]) == [-1.0] * 768
    finally:
        with Session(env["engine"]) as db:
            db.execute(delete(CompilationRow).where(CompilationRow.kb_id == kb))
            db.execute(delete(CompilationVersion).where(CompilationVersion.file_id == page))
            db.execute(delete(CompilationTemplateGroup).where(CompilationTemplateGroup.id.in_(group_ids)))
            db.commit()
        with Session(env["engine"]) as reader:
            assert reader.scalar(select(CompilationTemplateGroup.id).where(CompilationTemplateGroup.id.in_(group_ids))) is None


def index_filter(parts: list[str]) -> str:
    return f"pk in {json.dumps(parts)}"


@pytest.mark.external_consumer
def test_web_raptor_structure_read_and_delete(search_api: dict[str, Any]) -> None:
    from api.db.services.task_service import GRAPH_RAPTOR_FAKE_DOC_ID
    from tests.support.web_consumer import pinned_web_checkout

    env = search_api
    kb, owner = env["dataset"], env["owners"][0]
    root, _ = pinned_web_checkout()
    index = CompilationIndex(owner, kb, "search_" + kb)
    graphs = [
        {"id": uuid4().hex, "doc_id": doc, "compile_kwd": "raptor_graph", "content_with_weight": json.dumps({"entities": [{"id": "node", "name": "Summary " + doc}], "relations": []})}
        for doc in (env["doc"], GRAPH_RAPTOR_FAKE_DOC_ID)
    ]
    receipts = index.write(graphs)
    with Session(env["engine"]) as db:
        for graph, manifest in zip(graphs, receipts, strict=True):
            db.add(CompilationRow(tenant_id=owner, kb_id=kb, id=graph["id"], doc_id=graph["doc_id"], kind="raptor_graph", domain="raptor", payload=manifest))
        db.commit()
    try:
        script = Path(__file__).resolve().parents[1] / "support/raptor_web_consumer.mts"
        result = subprocess.run(
            [str(tsx_runner(root)), "--tsconfig", str(root / "tsconfig.app.json"), str(script)],
            cwd=root,
            input=json.dumps({"base": env["base"], "token": env["jwt"], "dataset": kb, "doc": env["doc"]}),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, (result.stdout + result.stderr).replace(env["jwt"], "[redacted]")[-1500:]
        assert "RAPTOR consumer passed" in result.stdout
        with Session(env["engine"]) as db:
            assert not db.scalar(select(CompilationRow.id).where(CompilationRow.kb_id == kb, CompilationRow.domain == "raptor"))
        assert not env["reader"].query(index.collection, filter=index_filter([key for manifest in receipts for key in manifest["parts"]]), output_fields=["pk"], consistency_level="Strong")
    finally:
        with Session(env["engine"]) as db:
            db.execute(delete(CompilationRow).where(CompilationRow.kb_id == kb, CompilationRow.domain == "raptor"))
            db.commit()
        index.remove(receipts)


def test_delete_compiled_skill_branch_and_last_root(compiled_skills: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = compiled_skills
    kb, tenant = env["dataset"], env["owners"][0]
    original = {part for page in env["published"] for part in page["parts"]}
    assert skill_parts(env) == original
    assert request(env, "GET", "/any_skill").status_code == 404
    for method in ("GET", "HEAD"):
        unauthorized = request(env, method, "/skills", token="invalid")
        assert unauthorized.status_code in (401, 403) and unauthorized.headers["Cache-Control"] == "private, no-store"
    invalid = request(env, "GET", "/artifacts", params={"page": 0})
    assert invalid.status_code == 422 and invalid.headers["Cache-Control"] == "private, no-store"
    denied = request({**env, "dataset": env["foreign"]}, "HEAD", "/skills")
    assert denied.status_code == 404 and denied.content == b"" and denied.headers["Cache-Control"] == "private, no-store"
    opened = request(env, "GET", "/skills")
    assert opened.status_code == 200 and opened.headers["Cache-Control"] == "private, no-store"
    directory = opened.json()["data"]
    assert directory["can_delete"] is True and directory["total"] == 5 and "skill_with_weight" not in directory
    # An old exact-key query on DELETE must never clear the whole tree.
    for target in ("/skills", env["branch"]):
        for key in ("kwd", "skill_kwd"):
            assert request(env, "DELETE", target, params={key: "alternate"}).status_code == 422
        assert request(env, "DELETE", target, json={"kwd": "alternate"}).status_code == 422
    for suffix in ("/", "/%20", "/%09", "/%00", "/%FF", "/a%5Cb", "/a//b", "/%2F", "/a/%20"):
        assert request(env, "DELETE", "/skills" + suffix, allow_redirects=False).status_code == 422
    assert request(env, "GET", "/skills").json()["data"] == directory
    filtered = request(env, "GET", "/skills", params={"kwd": "root/北 #1"}).json()["data"]
    assert filtered["total"] == 1 and [r["kwd"] for r in filtered["tree"]] == ["root/北 #1"]
    assert filtered["tree"][0]["inlinks"] == filtered["tree"][0]["outlinks"] == 1
    assert request(env, "GET", "/skills", params={"kwd": "root/北"}).json()["data"]["tree"] == []
    selected = request(env, "GET", env["branch"])
    assert selected.status_code == 200 and selected.headers["Cache-Control"] == "private, no-store"
    detail = selected.json()["data"]
    assert detail["kwd"] == "root/北 #1" and detail["inlinks"] == ["root"] and detail["outlinks"] == ["unrelated-name"]
    assert detail["source_doc_ids"] == [env["doc"]] and not ({"skill_kwd", "md_with_weight", "children_kwd"} & detail.keys())
    assert request({**env, "dataset": env["foreign"]}, "DELETE", "/skills").status_code == 404
    assert request(env, "DELETE", env["branch"], token="invalid").status_code in (401, 403)
    with Session(env["engine"]) as db:
        membership = update(UserTenant).where(UserTenant.user_id == tenant, UserTenant.tenant_id == tenant)
        db.execute(membership.values(role="normal"))
        db.commit()
        assert request(env, "GET", "/skills").json()["data"]["can_delete"] is False
        assert request(env, "DELETE", env["branch"]).status_code == 404
        db.execute(membership.values(role="owner"))
        progress = update(Task).where(Task.id == env["task"])
        db.execute(progress.values(progress=0.5))
        db.commit()
        assert request(env, "DELETE", "/skills").status_code == 409
        assert request(env, "DELETE", env["branch"]).status_code == 409
        db.execute(progress.values(progress=1))
        db.commit()
    assert skill_parts(env) == original

    # Pause a read after it acquired the old page key. Retire that key with
    # another HTTP request, then resume: neither a stale page nor a 500.
    reading, resume = Event(), Event()
    read = CompilationIndex.read

    def delayed(index: CompilationIndex, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if rows[0].get("skill_kwd") == "unrelated-name":
            reading.set()
            assert resume.wait(10)
        return read(index, rows)

    with monkeypatch.context() as patch, ThreadPoolExecutor(1) as pool:
        patch.setattr(CompilationIndex, "read", delayed)
        fetch = pool.submit(request, env, "GET", "/skills/unrelated-name")
        try:
            assert reading.wait(10)
            assert request(env, "DELETE", env["branch"]).json()["data"] == {"deleted": 2}
        finally:
            resume.set()
        stale = fetch.result(timeout=10)
        assert stale.status_code == 404 and stale.json()["data"] is None
    assert request(env, "DELETE", env["branch"]).json()["data"] == {"deleted": 0}
    missing = request(env, "GET", env["branch"])
    assert missing.status_code == 404 and missing.headers["Cache-Control"] == "private, no-store"
    tree = request(env, "GET", "/skills").json()["data"]["tree"]
    assert [r["kwd"] for r in tree] == ["root", "alternate"]
    assert [r["kwd"] for r in tree[0]["children"]] == ["root/北 #1-more"]
    page = request(env, "GET", "/skills/root").json()["data"]
    assert page["outlinks"] == ["root/北 #1-more"]
    assert "- **root/北 #1/**" not in page["content_md"] and "- **root/北 #1-more/**" in page["content_md"]
    current = published_skills(env)
    receipt = next(row for row in current if row["compile_kwd"] == "skill_all")
    assert receipt["input_document_ids"] == [env["doc"]]
    assert receipt["method_generation"] == env["published"][-1]["method_generation"]
    assert skill_parts(env) == {part for body in current for part in body["parts"]}
    with Session(env["engine"]) as db:
        dataset = db.get(Knowledgebase, kb)
        assert dataset and dataset.skill_task_id == env["task"] and dataset.skill_task_finish_at
    assert request(env, "DELETE", "/skills/root").json()["data"] == {"deleted": 2}
    probe = request(env, "HEAD", "/skills")
    assert probe.status_code == 200 and probe.content == b"" and probe.headers["Cache-Control"] == "private, no-store"
    assert request(env, "DELETE", "/skills/alternate").json()["data"] == {"deleted": 2}
    probe = request(env, "HEAD", "/skills")
    assert probe.status_code == 404 and probe.content == b"" and probe.headers["Cache-Control"] == "private, no-store"
    assert request(env, "GET", "/skills").json()["data"] == {"kb_id": env["dataset"], "total": 0, "tree": [], "can_delete": False}
    assert not published_skills(env) and not published_skills(env, "skill_retired") and not skill_parts(env)
    with Session(env["engine"]) as db:
        dataset = db.get(Knowledgebase, kb)
        assert dataset and dataset.skill_task_id is None and dataset.skill_task_finish_at is None


def test_skill_deletion_compensates_failure_and_drains_retirement(compiled_skills: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = compiled_skills
    original = skill_parts(env)
    original_ids = {row["id"] for row in env["published"]}

    def fail_verify(index: CompilationIndex, rows: list[dict[str, Any]]) -> None:
        raise RuntimeError("injected index verification failure")

    async def fail_commit(db: AsyncSession) -> None:
        await db.flush()
        raise RuntimeError("injected SQL commit failure")

    for target, name, fail in [(CompilationIndex, "_verify", fail_verify), (AsyncSession, "commit", fail_commit)]:
        with monkeypatch.context() as patch:
            patch.setattr(target, name, fail)
            rejected = request(env, "DELETE", env["branch"])
            assert rejected.status_code == 503 and "injected" not in rejected.text
        assert skill_parts(env) == original
        assert {row["id"] for row in published_skills(env)} == original_ids
        assert not published_skills(env, "skill_retired")
        assert request(env, "GET", env["branch"]).json()["data"]["content_md"].endswith("長" * 18000)

    # If COMMIT reached SQL before its acknowledgement was lost, the new
    # immutable keys are now active. Compensation must not delete them.
    commit = AsyncSession.commit

    async def lost_acknowledgement(db: AsyncSession) -> None:
        await commit(db)
        raise RuntimeError("lost commit acknowledgement")

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", lost_acknowledgement)
        assert request(env, "DELETE", env["branch"]).status_code == 503
    published = published_skills(env)
    assert len(published) == 4 and len(published_skills(env, "skill_retired")) == 1
    assert request(env, "GET", "/skills/root").json()["data"]["outlinks"] == ["root/北 #1-more"]
    assert request(env, "DELETE", env["branch"]).json()["data"] == {"deleted": 0}
    original = {key for row in published for key in row["parts"]}
    assert skill_parts(env) == original

    # An acknowledged physical delete with no effect must not count as
    # success. The SQL pointer swap is durable, including a cleanup receipt.
    with monkeypatch.context() as patch:
        patch.setattr(CompilationIndex, "remove", lambda *_: None)
        assert request(env, "DELETE", "/skills").status_code == 503
    assert not published_skills(env) and skill_parts(env) == original
    (receipt,) = published_skills(env, "skill_retired")
    assert set(receipt) == {"parts"} and set(receipt["parts"]) == original
    assert request(env, "GET", "/skills").json()["data"] == {"kb_id": env["dataset"], "total": 0, "tree": [], "can_delete": False}
    # A new compilation can publish the same logical names before a retry.
    # Drain precisely the old immutable keys and leave the new tree intact.
    index = env["index"]
    restored = index.write(index.read(published))
    with Session(env["engine"]) as db:
        for entry in restored:
            db.add(CompilationRow(id=entry["id"], kb_id=env["dataset"], tenant_id=env["owners"][0], doc_id=env["dataset"], kind=entry["compile_kwd"], domain="skill", payload=entry))
        db.commit()
    assert request(env, "DELETE", "/skills").json()["data"] == {"deleted": 0}
    assert not published_skills(env, "skill_retired")
    assert skill_parts(env) == {key for entry in restored for key in entry["parts"]}
    assert request(env, "GET", "/skills").json()["data"]["tree"]
    assert request(env, "DELETE", "/skills").json()["data"] == {"deleted": 4}
    assert not published_skills(env) and not published_skills(env, "skill_retired") and not skill_parts(env)
