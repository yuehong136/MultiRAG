"""Read document ingestion jobs using current dataset access and document ownership."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import Document, Knowledgebase, Task
from api.db.services.knowledgebase_service import KnowledgebaseService
from common.constants import TaskStatus


async def list_ingestion_tasks(db: AsyncSession, user_id: str, dataset_id: str | None) -> tuple[bool, list[dict[str, Any]] | str]:
    if dataset_id is not None and not await KnowledgebaseService.accessible_async(db, dataset_id, user_id):
        return False, "No authorization to access the dataset."

    # Python's page jobs have no separate submitter. Only show the caller's own
    # uploaded documents, even for team members with broader dataset access.
    query = (
        select(Task.id, Task.doc_id, Task.task_type, Task.progress, Task.create_time, Task.update_time, Document.kb_id, Document.run)
        .join(Document, Document.id == Task.doc_id)
        .join(Knowledgebase, Knowledgebase.id == Document.kb_id)
        .where(
            Document.created_by == user_id,
            Document.status == "1",
            Task.task_type.in_(("", "dataflow", "dataflow_rerun")),
            KnowledgebaseService._visibility_and_status_filter(user_id),
        )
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
