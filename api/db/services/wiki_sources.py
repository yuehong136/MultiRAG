"""Resolve the same tenant-scoped Wiki sources for the UI, worker and publisher."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import CompilationTemplateGroup, Document, Knowledgebase, UserCanvas
from api.db.services.compilation_template_group_service import GROUP_FIELD, compilation_group_ids
from api.utils.document_parser_mode import resolve_pipeline_id
from common.constants import TaskStatus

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
        name = obj.get("component_name") or item.get("component_name") or item.get("name")
        if not isinstance(name, str) or name.strip().casefold() != "compiler":
            continue
        params = {}
        for part in (item, item.get("params"), obj, obj.get("params")):
            if isinstance(part, dict):
                params.update(part)
        result[key] = params
    return result


def _groups(params: Data) -> list[str]:
    return compilation_group_ids({GROUP_FIELD: params.get("compilation_template_group_ids", params.get(GROUP_FIELD))})


def bindings(db: Session, kb: Knowledgebase, documents: Iterable[Document], *, user: str | None = None, lock: bool = False) -> dict[str, Binding]:
    """Batch by canvas and group. An explicit document binding takes priority."""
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
    options: dict[str, list[tuple[str, str, str, Any]]] = {}
    for doc in docs:
        config = doc.parser_config or {}
        choices = [(group, "", "", None) for group in compilation_group_ids(config)]
        flow = flows[doc.id]
        if flow in nodes:
            permission, compilers = nodes[flow]
            for node, params in compilers.items():
                override = config.get(node)
                effective = {**params, **override} if isinstance(override, dict) else params
                choices.extend((group, flow, permission, effective.get("llm_id")) for group in _groups(effective))
        options[doc.id] = choices
    groups = {group for choices in options.values() for group, *_ in choices}
    if not groups:
        return {}
    query = select(CompilationTemplateGroup).where(CompilationTemplateGroup.tenant_id == kb.tenant_id, CompilationTemplateGroup.id.in_(groups)).order_by(CompilationTemplateGroup.id)
    if lock:
        query = query.with_for_update(read=True).execution_options(populate_existing=True)
    templates = {g.id: t for g in db.scalars(query) for t in g.templates if t.get("kind") == "artifacts" and t.get("id")}
    resolved = {}
    for doc in docs:
        for group, flow, visibility, model in options[doc.id]:
            if group not in templates:
                continue
            template = templates[group]
            if isinstance(model, str) and model.strip():
                template = {**template, "pipeline_model": model.strip()}
            resolved[doc.id] = Binding(template, (doc.update_time, group, flow, visibility))
            break
    return resolved


def digest(selected: dict[str, Binding]) -> str:
    rows = [(doc, entry.template, entry.revision) for doc, entry in sorted(selected.items())]
    return hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def identifiers(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    return list(dict.fromkeys(x for x in value if isinstance(x, str) and x)) if isinstance(value, list) else []


def alteration(eligible: set[str], pages: list[Data]) -> Data:
    involved = {source for page in pages for source in identifiers(page.get("source_doc_ids"))}
    removed = sorted(involved - eligible)
    new = sorted(eligible - involved)
    return {"involved_doc_ids": sorted(involved), "eligible_doc_ids": sorted(eligible), "newly_uploaded_doc_ids": new, "removed_doc_ids": removed, "newly_uploaded": len(new), "removed": len(removed)}
