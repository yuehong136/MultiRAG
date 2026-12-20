"""Render the currently published RAPTOR summaries as a separate structure graph."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

import xxhash
from sqlalchemy import Connection, Engine, delete, select
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, Document, Knowledgebase
from api.db.services.task_service import GRAPH_RAPTOR_FAKE_DOC_ID
from common.doc_store.document_history import document_history
from core.utils.compilation_index import CompilationIndex
from core.utils.raptor_migration import summary_rows
from core.utils.raptor_utils import _as_extra_dict

Row = dict[str, Any]


def build_raptor_graph(rows: Iterable[Row]) -> Row:
    """Connect adjacent summary layers, leaving original chunks as node provenance."""
    entities: dict[str, Row] = {}
    layers: dict[int, list[str]] = {}
    for row in rows:
        text = row.get("content_with_weight", row.get("content"))
        if not isinstance(text, str) or not text.strip():
            continue
        try:
            layer = int(row.get("raptor_layer_int") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if layer <= 0:
            continue
        node = xxhash.xxh128(text.encode("utf-8", "surrogatepass")).hexdigest()
        if node in entities:
            continue
        sources = row.get("source_chunk_ids")
        if not isinstance(sources, list) or not sources:
            sources = _as_extra_dict(row.get("extra")).get("source_chunk_ids")
        entities[node] = {"id": node, "name": " ".join(text.split()[:16]), "description": text, "source_chunk_ids": list(sources) if isinstance(sources, list) else []}
        layers.setdefault(layer, []).append(node)
    relations = [{"from": parent, "to": child} for level in sorted(layers) for parent in layers[level] for child in layers.get(level - 1, [])]
    return {"entities": list(entities.values()), "relations": relations}


def refresh_raptor_graph(bind: Engine | Connection, tenant: str, dataset: str, index: str, doc_id: str) -> None:
    """Re-read under the summary writer's lock so an older callback cannot resurrect a cleared graph."""
    with Session(bind) as db:
        kb = db.scalar(select(Knowledgebase).where(Knowledgebase.id == dataset, Knowledgebase.tenant_id == tenant, Knowledgebase.status == "1").with_for_update())
        if not kb:
            return
        target = CompilationIndex(tenant, dataset, kb.name)
        if target.collection != index:
            raise ValueError("RAPTOR graph collection does not match the dataset")
        if doc_id != GRAPH_RAPTOR_FAKE_DOC_ID and not db.scalar(select(Document.id).where(Document.kb_id == dataset, Document.id == doc_id, Document.status == "1")):
            return

        summaries = summary_rows(document_history(target.store, index, dataset, doc_id))
        graph = build_raptor_graph(summaries[key] for key in sorted(summaries))
        scope = (CompilationRow.tenant_id == tenant, CompilationRow.kb_id == dataset, CompilationRow.domain == "raptor", CompilationRow.doc_id == doc_id)
        old = list(db.scalars(select(CompilationRow.payload).where(*scope)))
        published: list[Row] = []
        if graph["entities"]:
            row = {
                "id": xxhash.xxh64(f"raptor_graph:{dataset}:{doc_id}".encode("utf-8", "surrogatepass")).hexdigest(),
                "kb_id": dataset,
                "doc_id": doc_id,
                "compile_kwd": "raptor_graph",
                "compilation_template_kind_kwd": "raptor",
                "content_with_weight": json.dumps(graph, ensure_ascii=False),
                "available_int": 0,
            }
            published = target.write([row])
        try:
            db.execute(delete(CompilationRow).where(*scope))
            for manifest in published:
                db.add(CompilationRow(tenant_id=tenant, kb_id=dataset, domain="raptor", id=manifest["id"], doc_id=doc_id, kind="raptor_graph", payload=manifest))
            db.commit()
        except BaseException:
            db.rollback()
            # A failed commit acknowledgement can still leave the new generation visible.
            if published and published != list(db.scalars(select(CompilationRow.payload).where(*scope))):
                target.remove(published)
            raise
        target.remove(old)
