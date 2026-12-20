"""SQL projections shared by the worker, knowledge views and file history."""

from __future__ import annotations

import difflib
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import CompilationVersion, Knowledgebase, UserTenant
from api.db.services.knowledgebase_service import KnowledgebaseService

Row = dict[str, Any]


async def dataset(db: AsyncSession, kb_id: str, user_id: str, *, write: bool = False) -> Knowledgebase | None:
    stmt = select(Knowledgebase).where(Knowledgebase.id == kb_id, KnowledgebaseService._visibility_and_status_filter(user_id))
    if write:
        stmt = stmt.where(
            select(UserTenant.id).where(UserTenant.user_id == user_id, UserTenant.tenant_id == Knowledgebase.tenant_id, UserTenant.status == "1", UserTenant.role.in_(("owner", "admin"))).exists()
        ).with_for_update()
    return await db.scalar(stmt)


def page_payload(row: Row, *, detail: bool = True) -> Row:
    result = {"id": row["id"], "slug": row["slug_kwd"], "page_type": row["page_type_kwd"], "title": row.get("title_kwd") or row["slug_kwd"], "summary": row.get("summary_with_weight", "")}
    if detail:
        result.update(
            content_md_rendered=row["content_with_weight"],
            entity_names=row.get("entity_names_kwd", []),
            outlinks=row.get("outlinks_kwd", []),
            related_kb_pages=row.get("related_kb_pages_kwd", []),
            source_chunk_ids=row.get("source_chunk_ids", []),
            source_doc_ids=row.get("source_doc_ids", []),
        )
    return result


def page_version(tenant: str, kb: str, previous: str, row: Row, author: str, title: str, comments: str) -> CompilationVersion:
    after = row["content_with_weight"]
    slug = row["slug_kwd"]
    diff = "\n".join(difflib.unified_diff(previous.splitlines(), after.splitlines(), fromfile=slug, tofile=slug, lineterm=""))
    return CompilationVersion(
        tenant_id=tenant,
        kb_id=kb,
        file_id=row["id"],
        author_id=author,
        message=title,
        snapshot={"slug": slug, "page_type_kwd": row["page_type_kwd"], "comments": comments, "content_after": after, "diff": diff},
    )


def public_version(version: CompilationVersion, *, detail: bool = False) -> Row:
    return {
        "id": version.id,
        "kb_id": version.kb_id,
        "file_id": version.file_id,
        "user_id": version.author_id or None,
        "title": version.message,
        "create_time": version.create_time,
        **{key: value for key, value in version.snapshot.items() if detail or key not in {"content_after", "diff"}},
    }
