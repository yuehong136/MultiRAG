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
        if not isinstance(ids, list) or len(ids) != 1 or not row.get("doc_id"):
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


async def visible_graph_sources(db: AsyncSession, kb: Knowledgebase, kind: str) -> tuple[list[Data], bool, dict[str, list[Data]]]:
    """Bind the graph and its source rows to the same publication signature."""
    graphs = list(await db.scalars(select(CompilationRow.payload).where(*scope(kb, kind)).order_by(CompilationRow.id)))
    if not graphs:
        return [], False, {}
    inputs = _group_sources(await db.scalars(_inputs(kb)), await db.scalars(_groups(kb)), kind)
    versions = {key: signature(rows) for (_, key), rows in inputs.items()}
    live = [g for g in graphs if g["input_signature"] == versions.get(g["compilation_template_ids"][0])]
    keys = {g["compilation_template_ids"][0] for g in live}
    return live, len(live) != len(graphs), {key: rows for (_, key), rows in inputs.items() if key in keys}


async def visible_graphs(db: AsyncSession, kb: Knowledgebase, kind: str) -> tuple[list[Data], bool]:
    graphs, stale, _ = await visible_graph_sources(db, kb, kind)
    return graphs, stale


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
        return False, "No authorization."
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


def retire(db: Session, kb: Knowledgebase, job: str) -> None:
    old = db.scalars(delete(CompilationRow).where(*scope(kb, _TASK_KINDS.get(job))).returning(CompilationRow.payload))
    parts = [pk for manifest in old for pk in manifest.get("parts", [])]
    if parts:
        db.add(CompilationRow(id=uuid4().hex, tenant_id=kb.tenant_id, kb_id=kb.id, domain=_RETIRED, kind=_RETIRED, doc_id=kb.id, payload={"parts": parts}))


def drain(db: Session, index: CompilationIndex) -> None:
    """Cleanup failure must not roll back or misreport an already committed publication."""
    try:
        rows = db.scalars(
            delete(CompilationRow).where(CompilationRow.tenant_id == index.tenant_id, CompilationRow.kb_id == index.kb_id, CompilationRow.domain == _RETIRED).returning(CompilationRow.payload)
        )
        index.remove_verified(list(rows))
        db.commit()
    except Exception:
        db.rollback()
        logging.exception("Retired structure parts remain queued for cleanup")


def clear_structure(db: Session, kb: Knowledgebase, user: str, job: str, *, wipe: bool, expected_task_id: str | None) -> tuple[bool, Any]:
    if job not in STRUCTURE_TASKS or not _lock_writable(db, kb, user):
        return False, "No authorization."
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
