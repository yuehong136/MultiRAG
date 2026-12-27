"""Fold published document entities by template without calling extraction models again."""

from __future__ import annotations

import json
from datetime import datetime
from itertools import batched
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, Document, Knowledgebase, Task
from api.db.services import dataset_structure_service as structures
from api.db.services.task_service import GRAPH_RAPTOR_FAKE_DOC_ID, has_canceled
from common.exceptions import TaskCanceledException
from core.advanced_rag.knowlege_compile._common import stable_row_id
from core.advanced_rag.knowlege_compile.structure import _struct_graph_entity, _struct_graph_relation
from core.utils.compilation_index import CompilationIndex

Data = dict[str, Any]


def _merge_source(target: Data, row: Data) -> None:
    sources = target.setdefault("sources", {})
    chunks = sources.setdefault(row["doc_id"], {})
    ids = row.get("source_chunk_ids") or []
    for key in [ids] if isinstance(ids, str) else ids:
        if isinstance(key, str) and key and key != "-1":
            chunks[key] = None


def _finish_source(target: Data) -> None:
    sources = target.pop("sources")
    target["source_doc_ids"] = list(sources)
    target["source_chunk_ids"] = list(dict.fromkeys(key for keys in sources.values() for key in keys))
    target["sources"] = [{"document_id": doc, "chunk_ids": list(ids)} for doc, ids in sources.items()]


def merge_graph(rows: list[Data]) -> Data:
    """Group within one saved template. Never bridge edges across inferred compile types."""
    entities: dict[tuple[str, str, str], Data] = {}
    labels: dict[tuple[str, str], str] = {}
    edges: dict[tuple[str, str, str, str], Data] = {}
    for row in rows:
        mode = row["compile_kwd"]
        payload = json.loads(row["content_with_weight"])
        if not isinstance(payload, dict):
            raise ValueError("Invalid published structure")
        if row["knowledge_graph_kwd"] == "relation":
            link = _struct_graph_relation({**payload, "source": row.get("from_entity_kwd") or payload.get("source"), "target": row.get("to_entity_kwd") or payload.get("target")})
            if link:
                key = mode, link["from"].casefold(), link["type"].casefold(), link["to"].casefold()
                _merge_source(edges.setdefault(key, link), row)
        else:
            entity = _struct_graph_entity(payload)
            if not entity or entity["name"] == "-1":
                continue
            identity = mode, entity["name"].casefold(), entity["type"].casefold()
            labels.setdefault((identity[0], identity[1]), entity["name"])
            current = entities.setdefault(identity, entity)
            if current is not entity:
                current["mention_count"] += entity["mention_count"]
                current["aliases"] = list(dict.fromkeys([*current["aliases"], *entity["aliases"]]))
                if len(entity["description"]) > len(current["description"]):
                    current["description"] = entity["description"]
            _merge_source(current, row)
    relations = []
    for (mode, src, _, dst), edge in edges.items():
        if src == dst or (mode, src) not in labels or (mode, dst) not in labels:
            continue
        edge["from"] = labels[mode, src]
        edge["to"] = labels[mode, dst]
        _finish_source(edge)
        relations.append(edge)
    for entity in entities.values():
        _finish_source(entity)
    return {"entities": list(entities.values()), "relations": relations}


def _build_rows(index: CompilationIndex, inputs: structures.Sources, task_id: str) -> list[Data]:
    rows = []
    for (kind, key), manifests in sorted(inputs.items()):
        source = []
        for batch in batched(manifests, 256):
            if has_canceled(task_id):
                raise TaskCanceledException("Structure build stopped")
            actual = index.read(list(batch))
            for row, manifest in zip(actual, batch, strict=True):
                if row.get("doc_id") != manifest["doc_id"] or row.get("compilation_template_ids") != [key]:
                    raise ValueError("Mismatched compiled source")
                source.append(row)
        graph = merge_graph(source)
        if graph["entities"]:
            rows.append(
                {
                    "id": stable_row_id("structure_kb", index.tenant_id, index.kb_id, kind, key),
                    "doc_id": index.kb_id,
                    "compile_kwd": "dataset_graph",
                    "knowledge_graph_kwd": "dataset_graph",
                    "compilation_template_ids": [key],
                    "compilation_template_kind_kwd": kind,
                    "input_signature": structures.signature(manifests),
                    "content_with_weight": json.dumps(graph, ensure_ascii=False),
                }
            )
    return rows


def _publish(db: Session, index: CompilationIndex, task: Data, inputs: structures.Sources, manifests: list[Data]) -> None:
    job = task["task_type"]
    # Lock documents before their dataset, as document removal does.
    list(db.scalars(select(Document.id).where(Document.kb_id == index.kb_id, Document.id.in_(task["doc_ids"])).order_by(Document.id).with_for_update()))
    kb = db.scalar(select(Knowledgebase).where(Knowledgebase.id == index.kb_id, Knowledgebase.tenant_id == index.tenant_id, Knowledgebase.status == "1").with_for_update())
    current = db.get(Task, task["id"], with_for_update=True, populate_existing=True)
    if (
        not kb
        or not current
        or current.doc_id != GRAPH_RAPTOR_FAKE_DOC_ID
        or current.task_type != job
        or getattr(kb, f"{job}_task_id") != current.id
        or not 0 <= current.progress < 1
        or current.digest != structures.input_digest(inputs)
        or inputs != structures.source_rows(db, kb, job, lock=True)
        or has_canceled(current.id)
    ):
        raise TaskCanceledException("Compiled documents or task binding changed")
    structures.retire(db, kb, job)
    for manifest in manifests:
        kind = manifest["compilation_template_kind_kwd"]
        key = manifest["compilation_template_ids"][0]
        manifest["input_document_ids"] = sorted({m["doc_id"] for m in inputs[kind, key]})
        db.add(CompilationRow(tenant_id=index.tenant_id, kb_id=kb.id, domain=structures.DOMAIN, kind=kind, id=manifest["id"], doc_id=kb.id, payload=manifest))
    now = datetime.now()
    setattr(kb, f"{job}_task_finish_at", now)
    current.progress = 1
    current.process_duration = (now - (current.begin_at or now)).total_seconds()
    current.progress_msg = f"Published {len(manifests)} structure graphs."
    db.commit()


def build_structure(engine: Engine, task: Data) -> None:
    with Session(engine) as db:
        try:
            kb = db.scalar(select(Knowledgebase).where(Knowledgebase.id == task["kb_id"], Knowledgebase.tenant_id == task["tenant_id"], Knowledgebase.status == "1"))
            job = task["task_type"]
            current = db.get(Task, task["id"], with_for_update=True)
            if not kb or not current or current.task_type != job or getattr(kb, f"{job}_task_id") != current.id or not 0 <= current.progress < 1:
                raise TaskCanceledException("Structure task expired")
            inputs = structures.source_rows(db, kb, job)
            if not inputs or current.digest != structures.input_digest(inputs) or structures.document_ids(inputs) != task["doc_ids"]:
                raise TaskCanceledException("Compiled documents changed")
            index = CompilationIndex(kb.tenant_id, kb.id, kb.name)
            current.progress = 0.1
            current.progress_msg = "Reading compiled document structures"
            db.commit()
            rows = _build_rows(index, inputs, task["id"])
            staged = index.write(rows)
            try:
                _publish(db, index, task, inputs, staged)
            except BaseException:
                db.rollback()
                # The database may have committed before the client lost its connection.
                published = list(
                    db.scalars(select(CompilationRow.payload).where(CompilationRow.tenant_id == index.tenant_id, CompilationRow.kb_id == index.kb_id, CompilationRow.domain == structures.DOMAIN))
                )
                index.remove_verified([m for m in staged if m not in published])
                raise
            structures.drain(db, index)
        except BaseException:
            db.rollback()
            kb = db.get(Knowledgebase, task["kb_id"], with_for_update=True, populate_existing=True)
            failed = db.get(Task, task["id"], with_for_update=True, populate_existing=True)
            if kb and kb.tenant_id == task["tenant_id"] and failed and 0 <= failed.progress < 1 and getattr(kb, f"{task['task_type']}_task_id") == failed.id:
                setattr(kb, f"{task['task_type']}_task_finish_at", datetime.now())
                failed.progress = -1
                failed.progress_msg = "Structure build could not publish. Check the compiled sources and retry."
                db.commit()
            raise
