"""Published document and Wiki records scoped to the real authenticated dataset fixture."""

from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow
from core.advanced_rag.knowlege_compile.structure import _structure_row
from core.advanced_rag.knowlege_compile.wiki import WIKI_PAGE_COMPILE_KWD
from core.utils.compilation_index import CompilationIndex

Data = dict[str, Any]


@pytest.fixture
def graph_sources(search_api: Data) -> Iterator[Data]:
    env = search_api
    tenant, other = env["owners"]
    kb, doc, template = env["dataset"], env["doc"], uuid4().hex
    env["journal"].event("reserve-graph-publication", scope=kb, document=doc, template=template)
    index = CompilationIndex(tenant, kb, "search_" + kb)
    rows = []
    for name in ("Orbit", "Mars", "Phobos", "Far"):
        payload = {"name": name, "description": name + " entry", "aliases": ["Red planet"] if name == "Mars" else []}
        rows.append(
            _structure_row(
                payload,
                "hypergraph",
                doc,
                ["e-" + name],
                [float(name == "Mars"), float(name != "Mars")] + [0.0] * 766,
                "entity",
                compilation_template_id=template,
                compilation_template_kind="knowledge_graph",
            )
        )
    for source, target in (("Orbit", "Mars"), ("Mars", "Phobos"), ("Phobos", "Far")):
        rows.append(
            _structure_row(
                {"source": source, "target": target}, "hypergraph", doc, [], [0.0, 1.0] + [0.0] * 766, "relation", compilation_template_id=template, compilation_template_kind="knowledge_graph"
            )
        )
    for item in rows:
        item["template_name"] = "Planets"
    for title, targets in (("Atlas", ["Earth", "Moon", "Unknown"]), ("Earth", ["Moon"]), ("Moon", ["Earth"]), ("Rare", ["Earth"]), ("Alone", ["Alone"])):
        rows.append(
            {
                "id": uuid4().hex,
                "doc_id": kb,
                "compile_kwd": WIKI_PAGE_COMPILE_KWD,
                "slug_kwd": "concept/" + title.lower(),
                "topic_kwd": "Astronomy",
                "page_type_kwd": "concept",
                "title_kwd": title,
                "content_with_weight": title + " article body",
                "summary_with_weight": "Lunar calendar" if title == "Rare" else title + " summary",
                "outlinks_int": len(targets),
                "outlinks_kwd": ["concept/" + target.lower() for target in targets],
                "source_doc_ids": [doc],
                "source_chunk_ids": ["entry-" + title],
                "entity_names_kwd": ["Uncommon"] if title == "Rare" else [],
            }
        )
    scope = CompilationRow.kb_id.in_([kb, env["second"]])
    try:
        published = index.write(rows)
        with Session(env["engine"]) as db:
            for row in published:
                db.add(
                    CompilationRow(
                        id=row["id"], kb_id=kb, tenant_id=tenant, doc_id=row["doc_id"], domain="structure" if row["compile_kwd"] == "hypergraph" else "artifact", kind=row["compile_kwd"], payload=row
                    )
                )
            for dataset, owner, source in ((kb, other, doc), (env["second"], tenant, doc), (kb, tenant, env["second_doc"])):
                invalid = {**published[1], "id": uuid4().hex, "name_kwd": "foreign", "doc_id": source}
                db.add(CompilationRow(id=invalid["id"], kb_id=dataset, tenant_id=owner, doc_id=source, domain="structure", kind="hypergraph", payload=invalid))
                if source == doc:
                    invalid_page = {**published[-2], "id": uuid4().hex, "title_kwd": "Private", "slug_kwd": "concept/private"}
                    db.add(CompilationRow(id=invalid_page["id"], kb_id=dataset, tenant_id=owner, doc_id=kb, domain="artifact", kind=WIKI_PAGE_COMPILE_KWD, payload=invalid_page))
            db.commit()
        yield {**env, "published": published, "index": index, "template": template}
    finally:
        with Session(env["engine"]) as db:
            db.execute(delete(CompilationRow).where(scope))
            db.commit()
            assert not db.scalar(select(CompilationRow.id).where(scope))
        env["journal"].event("graph-publication-absent", scope=kb)
