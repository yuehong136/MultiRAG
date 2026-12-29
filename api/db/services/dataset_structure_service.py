"""Dataset graph jobs. Input receipts bind a graph to the exact published document generation."""

from __future__ import annotations

import hashlib
import json
import logging
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import Select, delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, CompilationTemplateGroup, Document, Knowledgebase, Task, UserTenant
from api.db.services import wiki_sources
from api.db.services.compilation_service import _visible_dataset
from api.db.services.task_service import GRAPH_RAPTOR_FAKE_DOC_ID
from common import settings
from common.constants import STRUCTURE_TASKS, TaskStatus
from core.utils.compilation_index import CompilationIndex
from core.utils.redis_conn import REDIS_CONN

Data = dict[str, Any]
Sources = dict[tuple[str, str], list[Data]]
DOMAIN = "structure_kb"
_RETIRED = "structure_gc"
_TASK_KINDS = {"structure_graph": "knowledge_graph", "structure_mindmap": "mind_map", "timeline": "timeline", "session_graph": "session_graph", "session_essence": "session_essence"}


def structure_kind(value: str) -> str | None:
    raw = value.strip().lower().replace("-", "_")
    kind = {"graph": "knowledge_graph", "mindmap": "mind_map"}.get(raw, raw)
    return kind if kind in _TASK_KINDS.values() else None


def scope(kb: Knowledgebase, kind: str | None = None) -> tuple[Any, ...]:
    match = (CompilationRow.tenant_id == kb.tenant_id, CompilationRow.kb_id == kb.id, CompilationRow.domain == DOMAIN)
    return (*match, CompilationRow.kind == kind) if kind else match


def _inputs(kb: Knowledgebase) -> Select[tuple[Data]]:
    return (
        select(CompilationRow.payload)
        .join(Document, Document.id == CompilationRow.doc_id)
        .where(
            CompilationRow.tenant_id == kb.tenant_id,
            CompilationRow.kb_id == kb.id,
            CompilationRow.domain == "structure",
            CompilationRow.payload["doc_id"].astext == Document.id,
            CompilationRow.payload["knowledge_graph_kwd"].astext.in_(("entity", "relation")),
            Document.kb_id == kb.id,
            Document.status == "1",
            Document.run == TaskStatus.DONE.value,
        )
        .order_by(CompilationRow.id)
    )


def _groups(kb: Knowledgebase) -> Select[tuple[list[Data]]]:
    return select(CompilationTemplateGroup.templates).where(CompilationTemplateGroup.tenant_id == kb.tenant_id).order_by(CompilationTemplateGroup.id)


def _group_sources(rows: Iterable[Data], groups: Iterable[list[Data]], kind: str | None) -> Sources:
    # A pipeline can emit a template without a parser_config binding. Resolve
    # the saved child ID in this tenant only, rejecting ambiguous legacy IDs.
    known: dict[str, str | None] = {}
    for group in groups:
        for child in group:
            key = child.get("id")
            if key:
                known[key] = None if key in known else structure_kind(child.get("kind") or "")
    result: Sources = defaultdict(list)
    for row in rows:
        ids = row.get("compilation_template_ids")
        if row.get("scope_kwd", "doc") != "doc" or not isinstance(ids, list) or len(ids) != 1 or not isinstance(ids[0], str) or not row.get("doc_id"):
            continue
        active = known.get(ids[0])
        stored = row.get("compilation_template_kind_kwd")
        if active and (not stored or stored == active) and (not kind or kind == active):
            result[active, ids[0]].append(row)
    return result


def source_rows(db: Session, kb: Knowledgebase, job: str, *, lock: bool = False) -> Sources:
    groups = _groups(kb)
    if lock:
        groups = groups.with_for_update(read=True)
    return _group_sources(db.scalars(_inputs(kb)), db.scalars(groups), _TASK_KINDS.get(job))


def signature(rows: list[Data]) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def input_digest(inputs: Sources) -> str:
    return signature([{"kind": kind, "template": key, "version": signature(rows)} for (kind, key), rows in sorted(inputs.items())])


def document_ids(inputs: Sources) -> list[str]:
    return sorted({m["doc_id"] for rows in inputs.values() for m in rows})


async def structure_documents(db: AsyncSession, kb: Knowledgebase, kind: str) -> set[str]:
    """Read the last published input set even if its generation is now stale."""
    if kind == "tree":
        query = (
            select(CompilationRow.doc_id)
            .where(
                CompilationRow.tenant_id == kb.tenant_id,
                CompilationRow.kb_id == kb.id,
                CompilationRow.domain == "structure",
                CompilationRow.kind.in_(("tree", "page_index")),
                CompilationRow.payload["doc_id"].astext == CompilationRow.doc_id,
            )
            .distinct()
        )
        return set(await db.scalars(query))
    payload = CompilationRow.payload
    stmt = select(payload["input_document_ids"]).where(
        *scope(kb, kind),
        CompilationRow.doc_id == kb.id,
        payload["scope_kwd"].astext == "dataset",
        payload["compilation_template_kind_kwd"].astext == kind,
        payload["knowledge_graph_kwd"].astext.in_(("entity", "relation")),
        payload["doc_ids_kwd"] == payload["input_document_ids"],
    )
    rows = await db.stream_scalars(stmt.execution_options(yield_per=1000))
    return {doc async for ids in rows for doc in wiki_sources.identifiers(ids)}


def _published_graphs(kb: Knowledgebase, kind: str, inputs: Sources, graphs: list[Data]) -> tuple[list[Data], set[str]]:
    versions = {key: signature(rows) for (_, key), rows in inputs.items()}
    documents = {key: {row["doc_id"] for row in rows} for (_, key), rows in inputs.items()}
    grouped: dict[str, list[Data]] = defaultdict(list)
    for item in graphs:
        ids = item.get("compilation_template_ids")
        if isinstance(ids, list) and len(ids) == 1 and isinstance(ids[0], str):
            grouped[ids[0]].append(item)
    live: list[Data] = []
    for key, records in grouped.items():
        if key not in versions or any(row.get("input_signature") != versions[key] or row.get("doc_id") != kb.id or row.get("compilation_template_kind_kwd") != kind for row in records):
            continue
        if len(records) == 1 and records[0].get("compile_kwd") == "dataset_graph":
            live.extend(records)
        elif all(
            row.get("scope_kwd") == "dataset"
            and row.get("publication_size") == len(records)
            and row.get("knowledge_graph_kwd") in ("entity", "relation")
            and row.get("doc_ids_kwd")
            and row["doc_ids_kwd"] == row.get("input_document_ids")
            and documents[key].issuperset(row["doc_ids_kwd"])
            for row in records
        ):
            live.extend(records)
    return live, set(grouped)


def research_graphs(db: Session, kb: Knowledgebase, records: list[Data]) -> list[Data]:
    """Research must use the same complete generation as the graph reader."""
    live, _ = _published_graphs(kb, "knowledge_graph", source_rows(db, kb, "structure_graph"), records)
    return [row for row in live if row.get("scope_kwd") == "dataset"]


async def visible_graph_sources(db: AsyncSession, kb: Knowledgebase, kind: str, user: str) -> tuple[list[Data], bool, dict[str, list[Data]]]:
    """Bind the graph and its source rows to the same publication signature."""
    graphs: list[Data] = list(await db.scalars(select(CompilationRow.payload).where(*scope(kb, kind)).order_by(CompilationRow.id)))
    inputs = _group_sources(await db.scalars(_inputs(kb)), await db.scalars(_groups(kb)), kind)
    live, grouped = _published_graphs(kb, kind, inputs, graphs)
    keys = {g["compilation_template_ids"][0] for g in live}
    sources = {key: rows for (_, key), rows in inputs.items() if key in keys}
    # Never replace a failed publication check with an unverified graph.
    # For templates without any publication, preview only documents whose
    # current compiler binding the reader can still see.
    missing = {key for _, key in inputs if key not in grouped}
    if missing:
        docs = await db.scalars(select(Document).where(Document.kb_id == kb.id, Document.status == "1", Document.run == TaskStatus.DONE.value))
        selected = await db.run_sync(wiki_sources.template_bindings, kb, list(docs), {kind}, user=user)
        allowed = {(doc, entry.template["id"]) for doc, entries in selected.items() for entry in entries}
        for (_, key), rows in inputs.items():
            if key in missing and (preview := [row for row in rows if (row["doc_id"], key) in allowed]):
                sources[key] = preview
    return live, len(live) != len(graphs), sources


def _conflict(db: Session, kb: Knowledgebase, job: str, *, include_self: bool) -> bool:
    # A full rebuild overlaps every individual one. Independent types may run concurrently.
    names = [key for key in STRUCTURE_TASKS if job == "structure" or key in {"structure", job}]
    ids = [getattr(kb, f"{key}_task_id") for key in names if key != job or include_self]
    return db.scalar(select(Task.id).where(Task.id.in_(ids), Task.progress >= 0, Task.progress < 1).limit(1)) is not None


def _lock_writable(db: Session, kb: Knowledgebase, user: str) -> bool:
    membership = (
        select(UserTenant.id).where(UserTenant.user_id == user, UserTenant.tenant_id == kb.tenant_id, UserTenant.status == "1", UserTenant.role.in_(("owner", "admin"))).with_for_update(read=True)
    )
    if not db.scalar(membership):
        return False
    # The same predicate as the GET action flag, including self-owned workspaces.
    visible = _visible_dataset(kb.id, user, write=True).where(Knowledgebase.tenant_id == kb.tenant_id)
    return db.scalar(visible.with_for_update().execution_options(populate_existing=True)) is not None


def queue_structure(db: Session, kb: Knowledgebase, user: str, job: str) -> tuple[bool, Any]:
    if job not in STRUCTURE_TASKS or not _lock_writable(db, kb, user):
        return False, "no authorization"
    if kb.status != "1" or _conflict(db, kb, job, include_self=True):
        return False, "An overlapping structure build is running."
    inputs = source_rows(db, kb, job)
    ids = document_ids(inputs)
    if not ids:
        return False, "No eligible compiled document structures."
    task_id = uuid4().hex
    task = Task(id=task_id, doc_id=GRAPH_RAPTOR_FAKE_DOC_ID, task_type=job, begin_at=datetime.now(), digest=input_digest(inputs), progress_msg="Queued structure rebuild")
    db.add(task)
    setattr(kb, f"{job}_task_id", task_id)
    setattr(kb, f"{job}_task_finish_at", None)
    db.flush()
    message = {"id": task_id, "task_type": job, "doc_id": task.doc_id, "doc_ids": ids, "compilation_dataset_id": kb.id}
    if not REDIS_CONN.queue_product(settings.get_svr_queue_name(0), message=message):
        db.rollback()
        return False, "Could not enqueue structure rebuild."
    db.commit()
    return True, {"task_id": task_id}


def admit_structure(db: Session, message: Data) -> Data | None:
    job = message.get("task_type")
    if job not in STRUCTURE_TASKS or message.get("doc_id") != GRAPH_RAPTOR_FAKE_DOC_ID or message.get("dataset_commit_id"):
        return None
    kb = db.scalar(select(Knowledgebase).where(Knowledgebase.id == message.get("compilation_dataset_id"), Knowledgebase.status == "1").with_for_update())
    if not kb or not message.get("id") or getattr(kb, f"{job}_task_id") != message["id"]:
        return None
    task = db.get(Task, message["id"])
    if not task or task.task_type != job or task.doc_id != GRAPH_RAPTOR_FAKE_DOC_ID or not 0 <= task.progress < 1:
        return None
    inputs = source_rows(db, kb, job)
    if task.digest != input_digest(inputs):
        task.progress = -1
        task.progress_msg = "Compiled structures changed before admission."
        setattr(kb, f"{job}_task_finish_at", datetime.now())
        return None
    ids = document_ids(inputs)
    if not ids or ids != message.get("doc_ids"):
        return None
    return {"id": task.id, "doc_id": task.doc_id, "doc_ids": ids, "task_type": job, "kb_id": kb.id, "tenant_id": kb.tenant_id, "language": kb.language}


def published_for_job(db: Session, kb: Knowledgebase, job: str) -> dict[str, Data]:
    query = select(CompilationRow.payload).where(*scope(kb, _TASK_KINDS.get(job)))
    previous: Iterable[Data] = db.scalars(query)
    return {row["id"]: row for row in previous}


def _queue_cleanup(db: Session, tenant: str, dataset: str, parts: list[str]) -> None:
    if parts:
        db.add(CompilationRow(id=uuid4().hex, tenant_id=tenant, kb_id=dataset, domain=_RETIRED, kind=_RETIRED, doc_id=dataset, payload={"parts": parts}))


def stage_retired(db: Session, tenant: str, dataset: str, records: list[Data]) -> bool:
    """Reserve immutable parts in the same transaction that removes their source."""
    parts = [key for record in records for key in record.get("parts", [])]
    _queue_cleanup(db, tenant, dataset, parts)
    return bool(parts)


def publish(db: Session, kb: Knowledgebase, job: str, previous: dict[str, Data], manifests: list[Data]) -> None:
    """Replace the selected kinds under the dataset lock. Keep unchanged rows and physical parts."""
    query = select(CompilationRow).where(*scope(kb, _TASK_KINDS.get(job))).with_for_update()
    existing = {row.id: row for row in db.scalars(query)}
    records = {item["id"]: item for item in manifests}
    if len(records) != len(manifests) or {key: row.payload for key, row in existing.items()} != previous:
        raise ValueError("Structure publication changed")
    obsolete = []
    for key, row in existing.items():
        incoming = records.pop(key, None)
        if incoming != row.payload:
            if incoming is None or incoming.get("parts") != row.payload.get("parts"):
                obsolete.extend(row.payload.get("parts", []))
            if incoming is None:
                db.delete(row)
            else:
                row.payload = incoming
    for key, incoming in records.items():
        kind = incoming["compilation_template_kind_kwd"]
        db.add(CompilationRow(id=key, tenant_id=kb.tenant_id, kb_id=kb.id, doc_id=kb.id, domain=DOMAIN, kind=kind, payload=incoming))
    _queue_cleanup(db, kb.tenant_id, kb.id, obsolete)


def discard_unpublished(db: Session, index: CompilationIndex, staged: list[Data]) -> None:
    """An interrupted commit might have succeeded. Remove only unpublished private keys."""
    reserved = {key for row in staged for key in row.get("parts", [])}
    if not reserved:
        return
    current = select(CompilationRow.payload).where(CompilationRow.tenant_id == index.tenant_id, CompilationRow.kb_id == index.kb_id, CompilationRow.domain == DOMAIN)
    active: Iterable[Data] = db.scalars(current)
    for row in active:
        reserved.difference_update(row.get("parts", []))
    _queue_cleanup(db, index.tenant_id, index.kb_id, sorted(reserved))
    db.commit()
    drain(db, index)


def retire(db: Session, kb: Knowledgebase, job: str) -> None:
    old: Iterable[Data] = db.scalars(delete(CompilationRow).where(*scope(kb, _TASK_KINDS.get(job))).returning(CompilationRow.payload))
    parts = [pk for manifest in old for pk in manifest.get("parts", [])]
    _queue_cleanup(db, kb.tenant_id, kb.id, parts)


def drain(db: Session, index: CompilationIndex) -> bool:
    """Cleanup failure must not roll back or misreport an already committed publication."""
    try:
        rows: Iterable[Data] = db.scalars(
            delete(CompilationRow).where(CompilationRow.tenant_id == index.tenant_id, CompilationRow.kb_id == index.kb_id, CompilationRow.domain == _RETIRED).returning(CompilationRow.payload)
        )
        pending = list(rows)
        if pending:
            index.remove_verified(pending)
        db.commit()
        return True
    except Exception:
        db.rollback()
        logging.exception("Retired structure parts remain queued for cleanup")
        return False


def clear_structure(db: Session, kb: Knowledgebase, user: str, job: str, *, wipe: bool, expected_task_id: str | None) -> tuple[bool, Any]:
    if job not in STRUCTURE_TASKS or not _lock_writable(db, kb, user):
        return False, "no authorization"
    task_id = getattr(kb, f"{job}_task_id")
    if kb.status != "1" or (expected_task_id is not None and expected_task_id != task_id):
        return False, "Task binding changed; refresh the trace."
    if wipe and _conflict(db, kb, job, include_self=False):
        return False, "An overlapping structure build is running."
    task = db.get(Task, task_id, with_for_update=True) if task_id else None
    if task and (task.task_type != job or task.doc_id != GRAPH_RAPTOR_FAKE_DOC_ID):
        return False, "Invalid structure task binding."
    if task and 0 <= task.progress < 1:
        if not REDIS_CONN.set(f"{task_id}-cancel", "x"):
            return False, "Cannot request task cancellation"
        task.progress = -1
        task.progress_msg = "Pause requested; retained the last published graph."
        setattr(kb, f"{job}_task_finish_at", datetime.now())
    if wipe:
        index = CompilationIndex(kb.tenant_id, kb.id, kb.name)
        retire(db, kb, job)
        if task:
            db.delete(task)
        setattr(kb, f"{job}_task_id", None)
        setattr(kb, f"{job}_task_finish_at", None)
    db.commit()
    if wipe:
        drain(db, index)
    return True, {}
