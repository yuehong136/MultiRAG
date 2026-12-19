"""Manage document ingestion jobs using current dataset access and document ownership."""

from typing import Any

from sqlalchemy import ColumnElement, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import Document, Knowledgebase, Task
from api.db.services.knowledgebase_service import KnowledgebaseService
from common.constants import TaskStatus


def _owned_jobs(user_id: str) -> tuple[ColumnElement[bool], ...]:
    return (
        Document.created_by == user_id,
        Document.status == "1",
        Task.task_type.in_(("", "dataflow", "dataflow_rerun")),
        KnowledgebaseService._visibility_and_status_filter(user_id),
    )


async def list_ingestion_tasks(db: AsyncSession, user_id: str, dataset_id: str | None) -> tuple[bool, list[dict[str, Any]] | str]:
    if dataset_id is not None and not await KnowledgebaseService.accessible_async(db, dataset_id, user_id):
        return False, "No authorization to access the dataset."

    # Python's page jobs have no separate submitter. Only show the caller's own
    # uploaded documents, even for team members with broader dataset access.
    query = (
        select(Task.id, Task.doc_id, Task.task_type, Task.progress, Task.create_time, Task.update_time, Document.kb_id, Document.run)
        .join(Document, Document.id == Task.doc_id)
        .join(Knowledgebase, Knowledgebase.id == Document.kb_id)
        .where(*_owned_jobs(user_id))
        .order_by(Task.create_time.desc(), Task.id.desc())
    )
    if dataset_id is not None:
        query = query.where(Document.kb_id == dataset_id)

    tasks = []
    for row in await db.execute(query):
        if row.progress >= 1:
            status = "COMPLETED"
        elif row.run == TaskStatus.CANCEL:
            status = "STOPPED"
        elif row.progress < 0:
            status = "FAILED"
        elif row.progress > 0:
            status = "RUNNING"
        else:
            status = "CREATED"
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


async def remove_ingestion_tasks(db: AsyncSession, user_id: str, task_ids: list[str]) -> tuple[bool, list[dict[str, str]] | str]:
    """Remove an entire selection or roll it back, preserving documents and index state."""
    # Python page jobs also carry the chunk IDs needed to clean up and reuse
    # parser output on a rerun. A task record with live references must stay.
    eligible = (
        select(Task.id)
        .join(Document, Document.id == Task.doc_id)
        .join(Knowledgebase, Knowledgebase.id == Document.kb_id)
        .where(
            *_owned_jobs(user_id),
            Task.id.in_(task_ids),
            Document.run.in_((TaskStatus.UNSTART, TaskStatus.DONE, TaskStatus.CANCEL, TaskStatus.FAIL)),
            or_(Task.progress <= 0, Task.progress >= 1, Document.run == TaskStatus.CANCEL),
            or_(Task.chunk_ids.is_(None), Task.chunk_ids == ""),
        )
        .order_by(Task.id)
        .with_for_update()
    )
    try:
        selected = list(await db.scalars(eligible))
        if not task_ids or len(selected) != len(task_ids):
            await db.rollback()
            return False, "One or more ingestion tasks cannot be removed."
        removed = await db.scalars(delete(Task).where(Task.id.in_(selected)).returning(Task.id))
        if set(removed) != set(task_ids):
            raise RuntimeError("Ingestion task removal was not confirmed")
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    return True, [{"task_id": identifier, "remove": "success"} for identifier in task_ids]
