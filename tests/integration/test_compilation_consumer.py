"""Pinned Web -> authenticated scratch HTTP -> PostgreSQL + live Milvus."""

import json
import os
import subprocess
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, CompilationVersion
from api.db.joint_services import tenant_model_service
from core.utils.compilation_index import CompilationIndex
from tests.support.dataset_search_http import request
from tests.support.dataset_search_http import search_api as search_api
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api
from tests.support.web_consumer import tsx_runner


def test_wiki_topics_count_published_articles_before_pagination(search_api: dict[str, Any]) -> None:
    env = search_api
    kb, owner = env["dataset"], env["owners"][0]
    added: list[str] = []

    def add(topic: str | None, page_type: str, *, kind: str = "artifact_page", tenant: str = owner, domain: str = "artifact", title: str = "") -> None:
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
        response = request(env, "GET", "/artifacts_topics", params={"page": page, "page_size": 1})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    with Session(env["engine"]) as db:
        try:
            add("empty", "topic", kind="artifact_page_topic", title="legacy")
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
            assert topics(1) == {"total": 3, "items": [{"topic": "Orchard", "title": "Fruit", "slug": "topic/Fruit", "page_count": 2}]}
            assert topics(2) == {"total": 3, "items": [{"topic": "zebra", "title": "Apple", "slug": "topic/Apple", "page_count": 1}]}
            assert topics(3) == {"total": 3, "items": [{"topic": "boats", "title": "boats", "slug": "boats", "page_count": 1}]}
            assert topics(4) == {"total": 3, "items": []}
            assert request({**env, "dataset": env["foreign"]}, "GET", "/artifacts_topics").status_code in (403, 404)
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
            "compile_kwd": "artifact_page",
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
        {"id": uuid4().hex, "compile_kwd": "artifact_page_topic", "topic_kwd": "Solar System", "slug_kwd": "topic/solar-system", "title_kwd": "Solar System", "content_with_weight": "Solar System"},
    ]

    for page_type in ("concept", "entity"):
        inputs.append(
            {
                "id": uuid4().hex,
                "compile_kwd": "artifact_page",
                "title_kwd": page_type.title(),
                "page_type_kwd": page_type,
                "slug_kwd": page_type + "/earth",
                "topic_kwd": "Solar System",
                "content_with_weight": "Earth",
                "outlinks_int": 0,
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
    manifests = index.write([{"kb_id": kb, "doc_id": kb, **r} for r in inputs])
    try:
        with Session(env["engine"]) as db:
            for m in manifests:
                domain = "structure" if m["compile_kwd"] in {"essence", "dataset_nav"} else "skill" if m["compile_kwd"].startswith("skill") else "artifact"
                db.add(CompilationRow(id=m["id"], kb_id=kb, tenant_id=owner, doc_id=m["doc_id"], kind=m["compile_kwd"], domain=domain, payload=m))
            db.commit()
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
        assert physical[0]["compile_kwd"] == "artifact_page" and list(physical[0]["q_768_vec"]) == [-1.0] * 768
    finally:
        with Session(env["engine"]) as db:
            db.execute(delete(CompilationRow).where(CompilationRow.kb_id == kb))
            db.execute(delete(CompilationVersion).where(CompilationVersion.file_id == page))
            db.commit()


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
