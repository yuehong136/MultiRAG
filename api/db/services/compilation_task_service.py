"""Compilation admission and publication for the synchronous ingestion worker."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, or_, select, text
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, Document, Knowledgebase, Task
from api.db.services import wiki_sources
from api.db.services.compilation_service import document_mark, page_version
from api.db.services.compilation_template_group_service import resolve_pipeline_templates, resolve_templates
from api.db.services.document_ingest_service import writable_kb
from api.db.services.task_service import GRAPH_RAPTOR_FAKE_DOC_ID, has_canceled
from api.utils.compiler_selector import CompilerSelection, compiler_selection
from common import settings
from common.constants import TaskStatus
from common.exceptions import TaskCanceledException
from core.utils.redis_conn import REDIS_CONN

Row = dict[str, Any]


def queue_compilation(db: Session, kb: Knowledgebase, user: str, domain: str) -> tuple[bool, Any]:
    if domain not in {"wiki", "skill"} or not writable_kb(db, kb.id, user, lock=True):
        return False, "No authorization."
    db.refresh(kb, with_for_update=True)
    binding = f"{domain}_task_id"
    task_id = getattr(kb, binding)
    running = db.get(Task, task_id) if task_id else None
    if running and 0 <= running.progress < 1:
        return False, "A compilation task is already running."
    docs = db.scalars(select(Document).where(Document.kb_id == kb.id, Document.status == "1", Document.run == TaskStatus.DONE.value).order_by(Document.id))
    fingerprint = ""
    if domain == "wiki":
        try:
            selected = wiki_sources.bindings(db, kb, docs, user=user)
        except ValueError as exc:
            return False, str(exc)
        fingerprint = wiki_sources.digest(selected)
        ids = list(selected)
    else:
        ids = [doc.id for doc in docs]
    if not ids:
        return False, "No eligible parsed documents in this dataset."
    task_id = uuid4().hex
    task = Task(id=task_id, doc_id=GRAPH_RAPTOR_FAKE_DOC_ID, task_type=domain, begin_at=datetime.now(), digest=fingerprint, progress_msg=f"created task {domain}")
    db.add(task)
    setattr(kb, binding, task_id)
    setattr(kb, f"{domain}_task_finish_at", None)
    db.flush()
    message = {"id": task_id, "task_type": domain, "doc_id": task.doc_id, "doc_ids": ids, "compilation_dataset_id": kb.id}
    if not REDIS_CONN.queue_product(settings.get_svr_queue_name(0), message=message):
        db.rollback()
        return False, "Could not enqueue compilation"
    db.commit()
    return True, {"task_id": task_id}


def admit_compilation(db: Session, message: Row) -> bool:
    domain = message.get("task_type")
    if domain not in {"wiki", "skill"}:
        return False
    kb = db.scalar(select(Knowledgebase).where(Knowledgebase.id == message.get("compilation_dataset_id"), Knowledgebase.status == "1").with_for_update(read=True))
    ids = message.get("doc_ids") or []
    if kb is None or not ids or getattr(kb, f"{domain}_task_id") != message["id"]:
        return False
    return set(db.scalars(select(Document.id).where(Document.id.in_(ids), Document.kb_id == kb.id))) == set(ids)


def last_shard(db: Session, task: Row) -> bool:
    """Serialize completions so two concurrent page tasks cannot both skip compilation."""
    doc_id = task["doc_id"]
    if not db.scalar(select(Document.id).where(Document.id == doc_id, Document.kb_id == task["kb_id"]).with_for_update()):
        raise TaskCanceledException("Document removed")
    tasks = list(db.scalars(select(Task).where(Task.doc_id == doc_id).order_by(Task.id).with_for_update().execution_options(populate_existing=True)))
    own = next((t for t in tasks if t.id == task["id"]), None)
    if own is None or own.progress < 0 or has_canceled(own.id):
        raise TaskCanceledException("Superseded compilation source")
    if own.progress >= 1:
        db.commit()
        return False
    last = all(t.id == own.id or t.progress >= 1 for t in tasks)
    if not last:
        own.progress = 1
    db.commit()
    return last


@contextmanager
def claim_finalizer(db: Session, task: Row) -> Iterator[None]:
    """Keep duplicate deliveries out across both finalizers' independent commits."""
    # A transaction-scoped lock is released on cancellation or worker disconnect.
    # Reject the second delivery before it can report success on the active task.
    with Session(db.get_bind().engine) as guard:
        key = f"document-finalizer:{task['doc_id']}:{task['id']}"
        if not guard.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key}):
            raise TaskCanceledException("Document finalizer already running")
        progress = guard.scalar(select(Task.progress).where(Task.id == task["id"], Task.doc_id == task["doc_id"]))
        if progress is None or not 0 <= progress < 1:
            raise TaskCanceledException("Document finalizer superseded")
        yield


def raptor_settings(config: Row) -> Row:
    """Use identical dataset defaults for explicit jobs and document finalizers."""
    defaults = {
        "use_raptor": True,
        "prompt": "Please summarize the following paragraphs. Be careful with the numbers, do not make things up. Paragraphs as following:\n      {cluster_content}\nThe above is the content you need to summarize.",
        "max_token": 256,
        "threshold": 0.1,
        "max_cluster": 64,
        "random_seed": 0,
        "scope": "file",
        "clustering_method": "gmm",
        "tree_builder": "raptor",
    }
    current = config.get("raptor") or {}
    return {**config, "raptor": {**defaults, **current} if current.get("use_raptor") else defaults}


def prepare_document_raptor(db: Session, task: Row) -> tuple[Row, list[str], str, str | None]:
    """Revalidate live ownership before changing the dataset or resolving a model."""
    dataset = task["kb_id"]
    doc = db.scalar(select(Document).where(Document.id == task["doc_id"], Document.kb_id == dataset, Document.status == "1").with_for_update())
    kb = db.scalar(select(Knowledgebase).where(Knowledgebase.id == dataset, Knowledgebase.tenant_id == task["tenant_id"], Knowledgebase.status == "1").with_for_update())
    own = db.scalar(select(Task).where(Task.id == task["id"], Task.doc_id == task["doc_id"]).with_for_update())
    if doc is None or kb is None or own is None or not 0 <= own.progress < 1 or has_canceled(own.id):
        raise TaskCanceledException("RAPTOR source no longer active")
    config = raptor_settings(kb.parser_config or {})
    if not ((kb.parser_config or {}).get("raptor") or {}).get("use_raptor"):
        kb.parser_config = config
    docs = [doc.id]
    if config["raptor"]["scope"] == "dataset":
        # A partial input set must never replace a complete dataset tree.
        ready = select(Document.id).where(Document.kb_id == dataset, Document.status == "1", Document.run == TaskStatus.DONE.value).order_by(Document.id)
        docs = sorted({doc.id, *db.scalars(ready)})
    name, embedding = kb.name, kb.tenant_embd_id or kb.embd_id
    db.commit()
    return config, docs, name, embedding


class NavigationConflict(Exception):
    """The navigation snapshot changed while the worker was generating summaries."""


def publish(db: Session, task: Row, domain: str, rows: list[Row], sources: list[Row]) -> None:
    """Validate bindings again under lock. Publish the complete replacement or none."""
    if not rows:
        raise ValueError("No compiled content was produced")
    kb_id, tenant = task["kb_id"], task["tenant_id"]
    ids = {s["id"] for s in sources}
    docs = {d.id: d for d in db.scalars(select(Document).where(Document.id.in_(ids), Document.kb_id == kb_id).order_by(Document.id).with_for_update().execution_options(populate_existing=True))}
    kb = db.scalar(select(Knowledgebase).where(Knowledgebase.id == kb_id, Knowledgebase.tenant_id == tenant, Knowledgebase.status == "1").with_for_update().execution_options(populate_existing=True))
    current = db.scalar(select(Task).where(Task.id == task["id"]).with_for_update().execution_options(populate_existing=True))
    if kb is None or current is None or current.progress < 0 or current.progress >= 1 or has_canceled(current.id) or ids != set(docs):
        raise TaskCanceledException("Superseded compilation")
    try:
        selected = wiki_sources.bindings(db, kb, docs.values(), lock=True) if domain == "wiki" else {}
    except ValueError as exc:
        raise TaskCanceledException("Wiki mode changed") from exc
    if domain == "wiki" and (set(selected) != ids or (current.digest and current.digest != wiki_sources.digest(selected))):
        raise TaskCanceledException("Wiki source binding changed")
    for source in sources:
        doc = docs[source["id"]]
        if domain != "structure" and (doc.run != TaskStatus.DONE.value or source.get("update_time", doc.update_time) != doc.update_time):
            raise TaskCanceledException("Compilation input no longer current")
        if domain == "wiki":
            if [selected[doc.id].template] != [template for template in source["templates"] if template["kind"] == "wiki"]:
                raise TaskCanceledException("Wiki template changed")
            continue
        if doc.status != "1" or (domain != "skill" and resolve_templates(db, tenant, doc.parser_config, lock=True) != source.get("bound_templates", source["templates"])):
            raise TaskCanceledException("Compilation source changed")
        snapshots: dict[CompilerSelection, dict[str, Row]] = {}
        for template in source["templates"]:
            if "pipeline_selector" not in template and "pipeline_template_ids" not in template:
                continue
            try:
                selection = compiler_selection(template.get("pipeline_selector"))
                if selection not in snapshots:
                    active = resolve_pipeline_templates(db, tenant, selection.parameters(), lock=True)
                    snapshots[selection] = {t["id"]: t for t in active}
            except ValueError as exc:
                raise TaskCanceledException("Pipeline compilation selection unavailable") from exc
            snapshot = snapshots[selection]
            saved = snapshot.get(template["id"])
            expected = {k: v for k, v in template.items() if k == "pipeline_origin_group" or not k.startswith("pipeline_")}
            if list(snapshot) != template.get("pipeline_template_ids") or not saved or saved != expected:
                raise TaskCanceledException("Pipeline compilation selection changed")
    scope = [CompilationRow.tenant_id == tenant, CompilationRow.kb_id == kb_id, CompilationRow.domain == domain]
    if domain == "structure":
        if current.doc_id != task["doc_id"] or ids != {task["doc_id"]}:
            raise TaskCanceledException("Source binding changed")
        source = sources[0]
        if "nav_snapshot" in source:
            live = db.scalars(select(CompilationRow.payload).where(*scope, CompilationRow.kind == "dataset_nav"))
            if {r["id"]: r for r in live} != source["nav_snapshot"]:
                raise NavigationConflict
            scope.append(or_(CompilationRow.doc_id == current.doc_id, CompilationRow.id.in_(source["nav_changed"])))
        else:
            scope.append(or_(CompilationRow.doc_id == current.doc_id, (CompilationRow.kind == "dataset_nav") & CompilationRow.payload["doc_ids_kwd"].contains([current.doc_id])))
    else:
        if current.doc_id != GRAPH_RAPTOR_FAKE_DOC_ID or current.task_type != domain or getattr(kb, f"{domain}_task_id") != current.id:
            raise TaskCanceledException("Task binding changed")
        setattr(kb, f"{domain}_task_finish_at", datetime.now())
    from core.utils.compilation_index import CompilationIndex

    index = CompilationIndex(tenant, kb_id, kb.name)
    old_manifests = list(db.scalars(select(CompilationRow.payload).where(*scope)))
    previous = {row["id"]: row for row in index.read([r for r in old_manifests if r["compile_kwd"] == "wiki_page"])}
    if domain == "wiki":
        wiki_sources.stamp(rows, ids)
    manifest = index.write(rows)
    try:
        if has_canceled(current.id):
            raise TaskCanceledException("Compilation cancelled during publication")
        db.execute(delete(CompilationRow).where(*scope))
        if domain == "wiki":
            wiki_sources.stage(db, tenant, kb_id, old_manifests)
        if domain != "structure":
            # Keep one input receipt per published dataset, even for sources
            # which produced no entities or wiki pages.
            receipt = next((m for m in manifest if m["compile_kwd"] in {"wiki_compilation_plan", "skill_all"}), manifest[0])
            receipt["input_document_ids"] = sorted(ids)
            if domain == "skill":
                receipt["method_generation"] = {"build": current.id, "documents": {key: document_mark(value) for key, value in docs.items()}}
        for row, entry in zip(rows, manifest, strict=True):
            if row["compile_kwd"] == "wiki_page":
                old = previous.get(row["id"], {}).get("content_with_weight", "")
                if old != row["content_with_weight"]:
                    db.add(page_version(tenant, kb_id, old, row, "", "Generate Wiki page", ""))
            db.add(CompilationRow(tenant_id=tenant, kb_id=kb_id, domain=domain, id=row["id"], doc_id=row.get("doc_id") or kb_id, kind=row["compile_kwd"], payload=entry))
        db.commit()
    except BaseException:
        db.rollback()
        visible = list(db.scalars(select(CompilationRow.payload).where(*scope)))
        if not visible or visible == old_manifests or not any(entry in visible for entry in manifest):
            index.remove(manifest)
        raise
    if domain == "wiki":
        try:
            wiki_sources.drain(db, index)
        except Exception:
            logging.warning("Wiki published. Retired parts await cleanup for dataset %s", kb_id, exc_info=True)
    else:
        index.remove(old_manifests)
