"""SQL projections shared by the worker, knowledge views and file history."""

from __future__ import annotations

import difflib
import hashlib
import json
from typing import Any, cast

from sqlalchemy import Select, Table, and_, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, CompilationVersion, Document, Knowledgebase, UserTenant
from api.db.services import wiki_sources
from api.db.services.knowledgebase_service import KnowledgebaseService

Row = dict[str, Any]


def document_mark(doc: Document) -> str:
    """No raw attribution or source details are copied to a derived method."""
    values = [doc.id, doc.kb_id, doc.update_time, doc.content_hash, doc.auth, doc.run, doc.status]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def _visible_dataset(kb_id: str, user_id: str, *, write: bool) -> Select[Knowledgebase]:
    stmt = select(Knowledgebase).where(Knowledgebase.id == kb_id, KnowledgebaseService._visibility_and_status_filter(user_id))
    if write:
        stmt = stmt.where(
            select(UserTenant.id).where(UserTenant.user_id == user_id, UserTenant.tenant_id == Knowledgebase.tenant_id, UserTenant.status == "1", UserTenant.role.in_(("owner", "admin"))).exists()
        )
    return stmt


async def dataset(db: AsyncSession, kb_id: str, user_id: str, *, write: bool = False) -> Knowledgebase | None:
    stmt = _visible_dataset(kb_id, user_id, write=write)
    return await db.scalar(stmt.with_for_update() if write else stmt)


async def can_write_dataset(db: AsyncSession, kb_id: str, user_id: str) -> bool:
    return bool(await db.scalar(select(_visible_dataset(kb_id, user_id, write=True).exists())))


def page_payload(row: Row, *, detail: bool = True) -> Row:
    result = {
        "id": row["id"],
        "slug": row["slug_kwd"].removeprefix(row["page_type_kwd"] + "/"),
        "page_type": row["page_type_kwd"],
        "title": row.get("title_kwd") or row["slug_kwd"],
        "summary": row.get("summary_with_weight", ""),
    }
    result["topic"] = row.get("topic_kwd") or ""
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


def detach_compilation(db: Session, tenant: str, kb_id: str, document_id: str, *, has_wiki: bool = True) -> list[Row]:
    """Invalidate dependent builds and remove only the affected Wiki sources.

    The source row and its dataset are already locked. Reusing a plan or a
    draft after any of its inputs disappears would reintroduce stale content.
    """
    row = cast(Table, CompilationRow.__table__)
    scope = (row.c.tenant_id == tenant, row.c.kb_id == kb_id)
    linked = select(row.c.domain).where(*scope, row.c.domain == "skill", or_(row.c.doc_id == document_id, row.c.payload["input_document_ids"].contains([document_id])))
    # Retire summaries that include this document with its graph. Unaffected
    # leaves remain readable even when their former parent is retired.
    ancestors = and_(row.c.domain == "structure", row.c.kind == "dataset_nav", row.c.payload["doc_ids_kwd"].contains([document_id]))
    methods = and_(row.c.domain.in_(("method", "structure_kb")), row.c.payload["input_document_ids"].contains([document_id]))
    stmt = delete(row).where(*scope, or_(methods, ancestors, and_(row.c.domain.in_(("structure", "raptor")), row.c.doc_id == document_id), row.c.domain.in_(linked))).returning(row)
    retired = [dict(item) for item in db.execute(stmt).mappings().all()]
    if has_wiki:
        retired.extend(wiki_sources.detach(db, tenant, kb_id, document_id))
    return retired


def restore_compilation(db: Session, kb: Knowledgebase, document_id: str, retired: list[Row]) -> None:
    """Restore a compensated write without overwriting a newer publication."""
    row = cast(Table, CompilationRow.__table__)
    for domain in {r["domain"] for r in retired}:
        if domain not in {"structure", "raptor", "wiki", "skill", "method", "structure_kb"}:
            raise ValueError("Unexpected compilation domain")
        rows = [r for r in retired if r["domain"] == domain]

        def owned(r: Row) -> bool:
            if r["tenant_id"] != kb.tenant_id or r["kb_id"] != kb.id:
                return False
            if domain == "structure_kb":
                return r["doc_id"] == kb.id and document_id in r["payload"].get("input_document_ids", [])
            if domain == "method":
                return r["kind"] == "skill_method" and r["doc_id"] == kb.id and document_id in r["payload"].get("input_document_ids", [])
            if domain not in {"structure", "raptor"} or r["doc_id"] == document_id:
                return True
            return domain == "structure" and r["kind"] == "dataset_nav" and r["doc_id"] == kb.id and document_id in r["payload"].get("doc_ids_kwd", [])

        if not all(owned(r) for r in rows):
            raise ValueError("Mismatched compilation recovery scope")
        if domain == "wiki" and "_after" in rows[0]:
            wiki_sources.restore(db, kb.tenant_id, kb.id, rows)
            continue
        query = select(row.c.id).where(row.c.tenant_id == kb.tenant_id, row.c.kb_id == kb.id, row.c.domain == domain)
        if domain in {"method", "structure_kb"}:
            query = query.where(row.c.id.in_([r["id"] for r in rows]))
        if domain in {"structure", "raptor"}:
            query = query.where(or_(row.c.doc_id == document_id, row.c.id.in_([r["id"] for r in rows])))
        if db.scalar(query.limit(1)) is None:
            db.execute(row.insert(), rows)
