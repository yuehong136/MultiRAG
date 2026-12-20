"""Manage document ingestion jobs using current dataset access and document ownership."""

import asyncio
import json
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import ColumnElement, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import Document, Knowledgebase, Task, User
from api.db.services.document_status_service import finish_status_write
from api.db.services.knowledgebase_service import KnowledgebaseService
from common.constants import RetCode, TaskStatus
from core.utils.task_runtime import TASK_CANCEL_MARKER, TASK_RUNTIME_TTL, checkpoint_key, discard_checkpoints, runtime_redis


class RemoveIngestionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tasks: list[str] = Field(min_length=1, max_length=100)

    @field_validator("tasks")
    @classmethod
    def validate_task_ids(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)) or any(not item or len(item) > 32 or "\x00" in item or any(c.isspace() for c in item) for item in value):
            raise ValueError("Invalid ingestion task IDs")
        return value


class TaskSelectionError(ValueError):
    def __init__(self, code: RetCode) -> None:
        self.code = code
        super().__init__("Ingestion task unavailable." if code == RetCode.NOT_FOUND else "Ingestion task state changed or does not allow this operation.")


def _owned_jobs(user_id: str | User) -> tuple[ColumnElement[bool], ...]:
    if isinstance(user_id, User):
        if not (user_id.is_superuser and user_id.is_active and user_id.status == "1"):
            raise PermissionError("Administrator access required")
        return (Knowledgebase.status == "1", Document.status == "1", Task.task_type.in_(("", "dataflow", "dataflow_rerun")))
    return (
        Document.created_by == user_id,
        Document.status == "1",
        Task.task_type.in_(("", "dataflow", "dataflow_rerun")),
        KnowledgebaseService._visibility_and_status_filter(user_id),
    )


async def list_ingestion_tasks(db: AsyncSession, user_id: str | User, dataset_id: str | None) -> tuple[bool, list[dict[str, Any]] | str]:
    if isinstance(user_id, str) and dataset_id is not None and not await KnowledgebaseService.accessible_async(db, dataset_id, user_id):
        return False, "No authorization to access the dataset."

    # Python's page jobs have no separate submitter. Only show the caller's own
    # uploaded documents, even for team members with broader dataset access.
    query = (
        select(Task.id, Task.doc_id, Task.task_type, Task.progress, Task.progress_msg, Task.create_time, Task.update_time, Document.kb_id, Document.run)
        .join(Document, Document.id == Task.doc_id)
        .join(Knowledgebase, Knowledgebase.id == Document.kb_id)
        .where(*_owned_jobs(user_id))
        .order_by(Task.create_time.desc(), Task.id.desc())
    )
    admin = isinstance(user_id, User)
    if admin:
        query = query.add_columns(Document.created_by, User.email).outerjoin(User, User.id == Document.created_by)
    if dataset_id is not None:
        query = query.where(Document.kb_id == dataset_id)

    tasks: list[dict[str, Any]] = []
    for row in await db.execute(query):
        if row.progress >= 1:
            status = "COMPLETED"
        elif row.run == TaskStatus.CANCEL or TASK_CANCEL_MARKER in (row.progress_msg or ""):
            status = "STOPPED"
        elif row.progress < 0:
            status = "FAILED"
        elif row.progress > 0:
            status = "RUNNING"
        else:
            status = "CREATED"
        if admin:
            tasks.append({"id": row.id, "user_id": row.created_by, "user": row.email or "", "document_id": row.doc_id, "status": status})
            if row.task_type in {"dataflow", "dataflow_rerun"} and status == "RUNNING":
                raw = await asyncio.to_thread(runtime_redis().get, checkpoint_key(row.id))
                if raw:
                    checkpoint = json.loads(raw)
                    if isinstance(checkpoint.get("path"), list):
                        tasks[-1]["step"] = len(checkpoint["path"])
            continue
        tasks.append(
            {
                "id": row.id,
                "dataset_id": row.kb_id,
                "document_id": row.doc_id,
                "user_id": user_id,
                "task_type": row.task_type,
                "status": status,
                "progress": row.progress,
                "create_time": row.create_time,
                "update_time": row.update_time,
            }
        )
    return True, tasks


async def _lock_selection(db: AsyncSession, user_id: str | User, task_ids: list[str]) -> tuple[dict[str, Document], list[Task]]:
    # Use document -> task lock order for both actions and recheck the owner
    # before disclosing a status conflict. Unknown and foreign IDs look alike.
    owned = (
        select(Document)
        .join(Task, Task.doc_id == Document.id)
        .join(Knowledgebase, Knowledgebase.id == Document.kb_id)
        .where(*_owned_jobs(user_id), Task.id.in_(task_ids))
        .order_by(Document.id)
        .with_for_update(of=Document)
        .execution_options(populate_existing=True)
    )
    docs = {doc.id: doc for doc in await db.scalars(owned)}
    jobs = (
        select(Task)
        .where(Task.id.in_(task_ids), Task.doc_id.in_(docs), Task.task_type.in_(("", "dataflow", "dataflow_rerun")))
        .order_by(Task.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    tasks = list(await db.scalars(jobs))
    if not task_ids or len(tasks) != len(task_ids):
        raise TaskSelectionError(RetCode.NOT_FOUND)
    return docs, tasks


async def remove_ingestion_tasks(db: AsyncSession, user_id: str | User, task_ids: list[str]) -> list[dict[str, str]]:
    """Remove an entire selection or roll it back, preserving documents and index state."""
    # Python page jobs also carry the chunk IDs needed to clean up and reuse
    # parser output on a rerun. A task record with live references must stay.
    try:
        docs, jobs = await _lock_selection(db, user_id, task_ids)
        for task in jobs:
            run = docs[task.doc_id].run
            if task.chunk_ids or run not in (TaskStatus.UNSTART, TaskStatus.DONE, TaskStatus.CANCEL, TaskStatus.FAIL) or (0 < task.progress < 1 and run != TaskStatus.CANCEL):
                raise TaskSelectionError(RetCode.CONFLICT)
        selected = [task.id for task in jobs]
        removed = await db.scalars(delete(Task).where(Task.id.in_(selected)).returning(Task.id))
        if set(removed) != set(task_ids):
            raise RuntimeError("Ingestion task removal was not confirmed")
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    await asyncio.to_thread(discard_checkpoints, task_ids)
    return [{"task_id": identifier, "remove": "success"} for identifier in task_ids]


# A worker may act immediately on a flag. Check the entire selection before
# publishing any flags, and compensate only writes owned by this request.
_STOP_TASKS = """
for _, key in ipairs(KEYS) do
    if redis.call("EXISTS", key) == 1 then return 0 end
end
for _, key in ipairs(KEYS) do
    redis.call("SET", key, ARGV[1], "EX", ARGV[2])
end
return 1
"""

_UNDO_STOP = """
for _, key in ipairs(KEYS) do
    if redis.call("GET", key) == ARGV[1] then redis.call("DEL", key) end
end
return 1
"""


async def stop_ingestion_tasks(db: AsyncSession, user_id: str | User, task_ids: list[str]) -> list[dict[str, str]]:
    """Cancel selected page jobs without clearing chunks or stopping sibling jobs."""
    return await finish_status_write(_stop_ingestion_tasks(db, user_id, task_ids))


async def _stop_ingestion_tasks(db: AsyncSession, user_id: str | User, task_ids: list[str]) -> list[dict[str, str]]:
    token = uuid4().hex
    pending: list[str] = []
    try:
        docs, tasks = await _lock_selection(db, user_id, task_ids)
        if any(task.progress >= 1 or (task.progress < 0 and TASK_CANCEL_MARKER not in (task.progress_msg or "")) for task in tasks):
            raise TaskSelectionError(RetCode.CONFLICT)

        message = f"\n{TASK_CANCEL_MARKER} Task stopped by user."
        active_ids: list[str] = []
        changed_docs: set[str] = set()
        for task in tasks:
            if TASK_CANCEL_MARKER in (task.progress_msg or ""):
                continue
            task.progress = -1
            task.progress_msg = (task.progress_msg or "") + message
            changed_docs.add(task.doc_id)
            active_ids.append(task.id)
        await db.flush()
        if changed_docs:
            active = set(await db.scalars(select(Task.doc_id).where(Task.doc_id.in_(changed_docs), Task.progress >= 0, Task.progress < 1)))
            for doc_id in changed_docs - active:
                doc = docs[doc_id]
                if doc.run in (TaskStatus.RUNNING, TaskStatus.SCHEDULE):
                    doc.run = TaskStatus.CANCEL.value
                    doc.progress = 0
                    doc.progress_msg = (doc.progress_msg or "") + message
            await db.flush()
            # A worker monitors the Redis flag and the SQL marker guards later writes.
            pending = [f"{identifier}-cancel" for identifier in active_ids]
            if not await asyncio.to_thread(runtime_redis().eval, _STOP_TASKS, len(pending), *pending, token, TASK_RUNTIME_TTL):
                pending = []
                raise TaskSelectionError(RetCode.CONFLICT)
        await db.commit()
    except BaseException:
        try:
            await db.rollback()
        finally:
            if pending:
                await asyncio.to_thread(runtime_redis().eval, _UNDO_STOP, len(pending), *pending, token)
        raise
    await asyncio.to_thread(discard_checkpoints, task_ids)
    return [{"id": identifier, "status": "STOPPED"} for identifier in task_ids]
