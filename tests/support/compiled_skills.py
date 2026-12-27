"""Isolated, published skill tree with independent SQL and Milvus readers."""

from collections.abc import Iterator
from datetime import datetime
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import numpy as np
import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, Document, Knowledgebase, Task
from api.db.services.compilation_service import document_mark
from common.constants import TaskStatus
from core.svr.dataset_skill_generator import SkillNode, skill_all_es_row, skill_node_es_row
from core.utils.compilation_index import CompilationIndex


@pytest.fixture
def compiled_skills(search_api: dict[str, Any]) -> Iterator[dict[str, Any]]:
    env = search_api
    tenant, other = env["owners"]
    kb = env["dataset"]
    index = CompilationIndex(tenant, kb, "search_" + kb)
    task = uuid4().hex
    key = "root/北 #1"
    env["journal"].event("reserve-compiled-skills", scope=kb, task=task)

    def node(name: str, *children: SkillNode) -> SkillNode:
        return SkillNode(0, name, name + " preview", np.ones(3), [env["doc"]], children=list(children), folder_name=name)

    leaf = node("unrelated-name")
    branch = node(key, leaf)
    sibling = node(key + "-more")
    root = node("root", branch, sibling)
    alternate = node("alternate")
    directory = skill_all_es_row(kb, [root, alternate])
    source = [skill_node_es_row(kb, current) for current in (root, branch, leaf, sibling, alternate)]
    source[1]["md_with_weight"] += "長" * 18000
    pages = index.write([*source, directory])
    sentinels = [
        CompilationRow(id=uuid4().hex, kb_id=dataset, tenant_id=owner, doc_id=dataset, kind=kind, domain=domain, payload={"skill_kwd": key})
        for dataset, owner, kind, domain in [
            (kb, other, "skill", "skill"),
            (env["second"], tenant, "skill", "skill"),
            (kb, tenant, "skill_method", "method"),
            (kb, tenant, "artifact_page", "artifact"),
        ]
    ]
    wiki = sentinels[-1]
    wiki.payload = {
        "id": wiki.id,
        "kb_id": kb,
        "compile_kwd": "artifact_page",
        "slug_kwd": "topic/overview",
        "page_type_kwd": "topic",
        "title_kwd": "Overview",
        "content_with_weight": "Other compiled content",
    }
    untouched = [row.id for row in sentinels]
    try:
        with Session(env["engine"]) as db:
            doc = db.get(Document, env["doc"])
            assert doc
            doc.run = TaskStatus.DONE.value
            db.add(Task(id=task, task_type="skill", doc_id=kb, progress=1))
            db.execute(update(Knowledgebase).where(Knowledgebase.id == kb).values(skill_task_id=task, skill_task_finish_at=datetime.now()))
            db.flush()
            pages[-1]["input_document_ids"] = [doc.id]
            pages[-1]["method_generation"] = {"build": task, "documents": {doc.id: document_mark(doc)}}
            db.add_all([CompilationRow(id=m["id"], kb_id=kb, tenant_id=tenant, doc_id=kb, kind=m["compile_kwd"], domain="skill", payload=m) for m in pages] + sentinels)
            db.commit()
        yield {**env, "task": task, "index": index, "published": pages, "branch": "/skills/" + quote(key)}
        with Session(env["engine"]) as db:
            assert set(db.scalars(select(CompilationRow.id).where(CompilationRow.id.in_(untouched)))) == set(untouched)
            assert db.get(Document, env["doc"]) is not None
    finally:
        with Session(env["engine"]) as db:
            db.execute(delete(CompilationRow).where(CompilationRow.kb_id.in_([kb, env["second"]])))
            db.execute(delete(Task).where(Task.id == task))
            db.commit()
            assert not db.scalar(select(CompilationRow.id).where(CompilationRow.kb_id.in_([kb, env["second"]])))
            assert db.get(Task, task) is None
        env["journal"].event("compiled-skills-sql-absent", scope=kb, task=task)


def skill_parts(env: dict[str, Any]) -> set[str]:
    rows = env["reader"].query(env["index"].collection, filter='compile_kwd in ["skill", "skill_all"]', output_fields=["pk"], consistency_level="Strong")
    return {row["pk"] for row in rows}


def published_skills(env: dict[str, Any], domain: str = "skill") -> list[dict[str, Any]]:
    with Session(env["engine"]) as db:
        return list(db.scalars(select(CompilationRow.payload).where(CompilationRow.kb_id == env["dataset"], CompilationRow.tenant_id == env["owners"][0], CompilationRow.domain == domain)))
