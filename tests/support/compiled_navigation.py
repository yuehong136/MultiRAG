"""Real navigation publication with siblings, duplicate file names and unrelated artifacts."""

from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, Document
from core.advanced_rag.knowlege_compile.dataset_nav import _make_nav_cluster_row, _make_nav_doc_row
from core.utils.compilation_index import CompilationIndex

Data = dict[str, Any]


def publish_navigation(env: Data) -> list[Data]:
    pages = env["index"].write(env["tree"])
    with Session(env["engine"]) as db:
        for item in pages:
            db.add(CompilationRow(id=item["id"], kb_id=env["dataset"], tenant_id=env["owners"][0], doc_id=item["doc_id"], domain="structure", kind="dataset_nav", payload=item))
        db.commit()
    return pages


def published_navigation(env: Data, domain: str = "structure") -> list[Data]:
    with Session(env["engine"]) as db:
        query = select(CompilationRow.payload).where(CompilationRow.tenant_id == env["owners"][0], CompilationRow.kb_id == env["dataset"], CompilationRow.domain == domain)
        if domain == "structure":
            query = query.where(CompilationRow.kind == "dataset_nav")
        return list(db.scalars(query))


def navigation_parts(env: Data) -> set[str]:
    rows = env["reader"].query(env["index"].collection, filter='compile_kwd == "dataset_nav"', output_fields=["pk"], consistency_level="Strong")
    return {r["pk"] for r in rows}


@pytest.fixture
def compiled_navigation(search_api: Data) -> Iterator[Data]:
    env = search_api
    tenant, other = env["owners"]
    kb = env["dataset"]
    index = CompilationIndex(tenant, kb, "search_" + kb)
    a, b, c = env["doc"], uuid4().hex, uuid4().hex
    env["journal"].event("reserve-compiled-navigation", scope=kb, documents=[a, b, c])
    red, blue, green = ([1.0 if i == axis else 0.0 for i in range(768)] for axis in range(3))
    tree = [
        _make_nav_cluster_row(kb, "navc_root", "Orchard and ocean", "root", 0, [a, b, c], red),
        _make_nav_cluster_row(kb, "navc_one", "Orchard", "navc_root", 1, [a, b], red),
        _make_nav_doc_row(kb, a, "Apple season", "navc_one", 2, red),
        _make_nav_doc_row(kb, b, "Pear orchard", "navc_one", 2, blue),
        _make_nav_cluster_row(kb, "navc_one_more", "Ocean", "navc_root", 1, [c], green),
        _make_nav_doc_row(kb, c, "Atlantic ocean", "navc_one_more", 2, green),
    ]
    sentinels = [
        CompilationRow(id=uuid4().hex, kb_id=dataset, tenant_id=owner, doc_id=dataset, kind=kind, domain=domain, payload={"sentinel": kind})
        for owner, dataset, kind, domain in [
            (other, kb, "dataset_nav", "structure"),
            (tenant, env["second"], "dataset_nav", "structure"),
            (tenant, kb, "essence", "structure"),
            (tenant, kb, "skill_method", "method"),
            (tenant, kb, "raptor_graph", "raptor"),
        ]
    ]
    untouched = [r.id for r in sentinels]
    scope = CompilationRow.kb_id.in_([kb, env["second"]])
    try:
        with Session(env["engine"]) as db:
            for identifier, name in [(b, "doc.txt"), (c, "tides.txt")]:
                db.add(Document(id=identifier, kb_id=kb, created_by=tenant, name=name, type="txt", parser_id="naive", parser_config={}))
            db.add_all(sentinels)
            db.commit()
        env = {**env, "tree": tree, "index": index, "docs": [a, b, c]}
        yield {**env, "published": publish_navigation(env)}
        with Session(env["engine"]) as db:
            assert set(db.scalars(select(CompilationRow.id).where(CompilationRow.id.in_(untouched)))) == set(untouched)
            assert set(db.scalars(select(Document.id).where(Document.kb_id == kb))) == {a, b, c}
    finally:
        with Session(env["engine"]) as db:
            db.execute(delete(CompilationRow).where(scope))
            db.execute(delete(Document).where(Document.id.in_([b, c])))
            db.commit()
            assert not db.scalar(select(CompilationRow.id).where(scope))
            assert not db.scalar(select(Document.id).where(Document.id.in_([b, c])))
        env["journal"].event("compiled-navigation-sql-absent", scope=kb)
