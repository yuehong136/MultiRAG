"""Resolve tenant-scoped compilation sources for the UI, worker and publisher."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, cast
from uuid import uuid4

from sqlalchemy import Table, bindparam, delete, select
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, Document, Knowledgebase, UserCanvas
from api.db.services.compilation_template_group_service import compilation_group_ids, selected_templates, template_mode
from api.utils.compiler_selector import GROUP_FIELD, CompilerSelection, compiler_parameters, compiler_selection
from api.utils.document_parser_mode import resolve_pipeline_id
from common.constants import TaskStatus
from core.utils.compilation_index import CompilationIndex

Data = dict[str, Any]


@dataclass(frozen=True)
class Binding:
    template: Data
    revision: tuple[Any, ...]


def _compilers(dsl: Any) -> dict[str, Data]:
    if isinstance(dsl, str):
        try:
            dsl = json.loads(dsl)
        except ValueError:
            return {}
    if isinstance(dsl, dict):
        dsl = dsl.get("dsl", dsl)
    nodes = dsl.get("components") if isinstance(dsl, dict) else None
    if not isinstance(nodes, dict):
        return {}
    result = {}
    for key, item in nodes.items():
        if not isinstance(item, dict):
            continue
        obj = item.get("obj") if isinstance(item.get("obj"), dict) else {}
        name = obj.get("component_name")
        if isinstance(name, str) and name.strip().casefold() == "compiler" and isinstance(obj.get("params"), dict):
            result[key] = obj["params"]
    return result


def bindings(db: Session, kb: Knowledgebase, documents: Iterable[Document], *, user: str | None = None, lock: bool = False) -> dict[str, Binding]:
    """The first eligible Wiki binding wins, with document settings first."""
    selected = template_bindings(db, kb, documents, {"wiki"}, user=user, lock=lock)
    chosen = {key: matches[0] for key, matches in selected.items()}
    if len({template_mode(source.template["config"]) for source in chosen.values()}) > 1:
        raise ValueError("All documents in a Wiki must use the same mode")
    return chosen


def template_bindings(db: Session, kb: Knowledgebase, documents: Iterable[Document], kinds: set[str], *, user: str | None = None, lock: bool = False) -> dict[str, list[Binding]]:
    """Batch by canvas and group. Keep every active template for structure previews."""
    docs = [doc for doc in documents if doc.kb_id == kb.id and doc.status == "1" and doc.run == TaskStatus.DONE.value]
    flows = {doc.id: resolve_pipeline_id(doc.pipeline_id, kb.pipeline_id) for doc in docs}
    flow_ids = set(flows.values()) - {""}
    nodes = {}
    if flow_ids:
        stmt = select(UserCanvas).where(UserCanvas.id.in_(flow_ids), UserCanvas.user_id == kb.tenant_id, UserCanvas.canvas_category == "dataflow_canvas").order_by(UserCanvas.id)
        if user is not None and user != kb.tenant_id:
            stmt = stmt.where(UserCanvas.permission == "team")
        if lock:
            stmt = stmt.with_for_update(read=True).execution_options(populate_existing=True)
        nodes = {row.id: (row.permission, _compilers(row.dsl)) for row in db.scalars(stmt)}
    options: dict[str, list[tuple[CompilerSelection, str, str, Any]]] = {}
    for doc in docs:
        config = doc.parser_config or {}
        choices: list[tuple[CompilerSelection, str, str, Any]] = [(CompilerSelection(GROUP_FIELD, group), "", "", None) for group in compilation_group_ids(config)]
        flow = flows[doc.id]
        if flow in nodes:
            permission, compilers = nodes[flow]
            for node, params in compilers.items():
                override = config.get(node, {})
                if not isinstance(override, dict):
                    continue
                try:
                    effective = compiler_parameters(params, override)
                    choice = compiler_selection(effective)
                except ValueError:
                    # Unmigrated or incomplete nodes cannot authorize a preview.
                    continue
                choices.append((choice, flow, permission, effective.get("llm_id")))
        options[doc.id] = choices
    selected = selected_templates(db, kb.tenant_id, {choice for choices in options.values() for choice, *_ in choices}, lock=lock)
    resolved: dict[str, list[Binding]] = {}
    for doc in docs:
        for choice, flow, visibility, model in options[doc.id]:
            group, templates = selected.get(choice, ("", []))
            for template in templates:
                if not template.get("id") or template.get("kind") not in kinds:
                    continue
                if isinstance(model, str) and model.strip():
                    template = {**template, "pipeline_model": model.strip()}
                resolved.setdefault(doc.id, []).append(Binding(template, (doc.update_time, group, flow, visibility, choice)))
    return resolved


def digest(selected: dict[str, Binding]) -> str:
    rows = [(doc, entry.template, entry.revision) for doc, entry in sorted(selected.items())]
    return hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def identifiers(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    return list(dict.fromkeys(x for x in value if isinstance(x, str) and x)) if isinstance(value, list) else []


def alteration(current: set[str], eligible: set[str], involved: set[str]) -> Data:
    # A pending parse or template change does not remove a document from the dataset.
    removed = sorted(involved - current)
    new = sorted(eligible - involved)
    return {"involved_doc_ids": sorted(involved), "eligible_doc_ids": sorted(eligible), "newly_uploaded_doc_ids": new, "removed_doc_ids": removed, "newly_uploaded": len(new), "removed": len(removed)}


RETIRED = "wiki_retired"


def stamp(rows: list[Data], documents: set[str]) -> None:
    """Attach provenance at publication, including non-searchable stages."""
    topics: dict[str, set[str]] = {}
    chunks: dict[str, set[str]] = {}
    pages: dict[str, Data] = {}
    for row in rows:
        kind = row["compile_kwd"]
        row["source_chunk_ids"] = identifiers(row.get("source_chunk_ids"))
        sources = identifiers(row.get("source_doc_ids"))
        if kind == "wiki_map_extract":
            sources = identifiers(row.get("doc_id"))
        if kind == "wiki_page":
            topic = row.get("topic_kwd", "")
            pages[row["slug_kwd"]] = row
            topics.setdefault(topic, set()).update(sources)
            chunks.setdefault(topic, set()).update(row["source_chunk_ids"])
        row["source_doc_ids"] = sources
    for row in rows:
        kind = row["compile_kwd"]
        if kind in {"wiki_compilation_plan", "wiki_reduce_result"}:
            row["source_doc_ids"] = sorted(documents)
        elif kind == "wiki_page_topic" and (topic := row.get("topic_kwd")) in topics:
            row["source_doc_ids"] = sorted(topics[topic])
            row["source_chunk_ids"] = sorted(chunks[topic])
        elif kind == "wiki_page_draft" and (page := pages.get(row.get("wiki_slug_kwd", ""))):
            row["source_doc_ids"] = page["source_doc_ids"]
            row["source_chunk_ids"] = page["source_chunk_ids"]


def _digest(rows: dict[str, Data]) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _scope(tenant: str, kb_id: str) -> tuple[Any, ...]:
    table = cast(Table, CompilationRow.__table__)
    return (table.c.tenant_id == tenant, table.c.kb_id == kb_id, table.c.domain == "wiki")


def _replace(db: Session, tenant: str, kb_id: str, changes: dict[str, Data]) -> None:
    if not changes:
        return
    table = cast(Table, CompilationRow.__table__)
    stmt = table.update().where(*_scope(tenant, kb_id), table.c.id == bindparam("key")).values(payload=bindparam("value"))
    db.execute(stmt, [{"key": key, "value": value} for key, value in changes.items()])


def _load(db: Session, tenant: str, kb_id: str) -> list[Data]:
    table = cast(Table, CompilationRow.__table__)
    return [dict(item) for item in db.execute(select(table).where(*_scope(tenant, kb_id))).mappings()]


def _legacy_sources(db: Session, tenant: str, kb_id: str, rows: dict[str, Data]) -> None:
    # Historical Milvus records carry provenance only inside the immutable body.
    # Resolve them in bulk; do not guess ownership for unattributed articles.
    old = [row for row in rows.values() if "source_doc_ids" not in row]
    if not old:
        return

    sources = list(rows.values())
    if any("parts" in item for item in old):
        name = db.scalar(select(Knowledgebase.name).where(Knowledgebase.id == kb_id, Knowledgebase.tenant_id == tenant))
        old = CompilationIndex(tenant, kb_id, name or "").read(old)
        restored = {item["id"]: item for item in old}
        sources = [restored.get(key, item) for key, item in rows.items()]
    inputs = {doc for row in rows.values() for doc in identifiers(row.get("input_document_ids"))}
    inputs.update(doc for row in sources if row.get("compile_kwd") == "wiki_map_extract" for doc in identifiers(row.get("doc_id")))
    stamp(sources, inputs)
    for item in sources:
        rows[item["id"]].update(source_doc_ids=item["source_doc_ids"], source_chunk_ids=item["source_chunk_ids"])


def detach(db: Session, tenant: str, kb_id: str, document: str) -> list[Data]:
    """Detach only the deleted document under the existing dataset lock."""
    records = _load(db, tenant, kb_id)
    current = {r["id"]: r["payload"] for r in records}
    sources = {key: dict(value) for key, value in current.items()}
    _legacy_sources(db, tenant, kb_id, sources)
    keep_chunks = {
        chunk for row in sources.values() if row["compile_kwd"] == "wiki_map_extract" and document not in identifiers(row["source_doc_ids"]) for chunk in identifiers(row.get("source_chunk_ids"))
    }
    missing = set()
    for row in sources.values():
        if identifiers(row.get("source_doc_ids")) == [document]:
            missing.update(identifiers(row.get("source_chunk_ids")))
    missing.difference_update(keep_chunks)
    retired: list[Data] = []
    replacements: dict[str, Data] = {}
    deleted = []
    for record in records:
        key = record["id"]
        row = sources[key]
        ids = identifiers(row.get("source_doc_ids"))
        inputs = identifiers(row.get("input_document_ids"))
        if document not in ids and document not in inputs:
            continue
        if ids == [document]:
            deleted.append(key)
            retired.append(record)
            del current[key]
            continue
        # Keep shared bodies immutable. A compensating transaction must restore
        # their exact reference arrays, but never retire their live physical keys.
        retired.append({**record, "_prior": record["payload"], "payload": {"parts": []}})
        row["source_doc_ids"] = [doc for doc in ids if doc != document]
        row["source_chunk_ids"] = [chunk for chunk in identifiers(row.get("source_chunk_ids")) if chunk not in missing]
        row["input_signature"] = ""
        if inputs:
            row["input_document_ids"] = [doc for doc in inputs if doc != document]
        current[key] = replacements[key] = row
    if deleted:
        table = cast(Table, CompilationRow.__table__)
        db.execute(table.delete().where(*_scope(tenant, kb_id), table.c.id.in_(deleted)))
    _replace(db, tenant, kb_id, replacements)
    if retired:
        retired[0]["_after"] = _digest(current)
    return retired


def restore(db: Session, tenant: str, kb_id: str, records: list[Data]) -> None:
    """Do not resurrect records replaced or edited during compensation."""
    current = {r["id"]: r["payload"] for r in _load(db, tenant, kb_id)}
    if _digest(current) != records[0]["_after"]:
        return
    table = cast(Table, CompilationRow.__table__)
    inserts = [{k: v for k, v in record.items() if k in table.c} for record in records if "_prior" not in record]
    if inserts:
        db.execute(table.insert(), inserts)
    _replace(db, tenant, kb_id, {record["id"]: record["_prior"] for record in records if "_prior" in record})


def stage(db: Session, tenant: str, kb_id: str, manifests: list[Data]) -> bool:
    parts = [part for manifest in manifests for part in manifest.get("parts", [])]
    if not parts:
        return False
    db.add(CompilationRow(tenant_id=tenant, kb_id=kb_id, domain=RETIRED, kind=RETIRED, id=uuid4().hex, doc_id=kb_id, payload={"parts": parts}))
    return True


def drain(db: Session, index: CompilationIndex) -> None:
    """Only acknowledge immutable keys after verified removal, never on timeout."""
    stmt = delete(CompilationRow).where(CompilationRow.tenant_id == index.tenant_id, CompilationRow.kb_id == index.kb_id, CompilationRow.domain == RETIRED).returning(CompilationRow.payload)
    try:
        pending = list(db.scalars(stmt))
        if pending:
            index.remove_verified(pending)
        db.commit()
    except BaseException:
        db.rollback()
        raise
