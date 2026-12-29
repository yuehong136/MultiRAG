"""Search the current, authorized publication, independently of source chunks."""

import json
from typing import Any

from fastapi import APIRouter, Query, Response
from sqlalchemy import select

from api.apps.restful_apis.compilation_api import DB, Read, User
from api.apps.restful_apis.file_commit_api import CommitRoute, success
from api.db.db_models import CompilationRow, Document
from api.db.joint_services import tenant_model_service
from api.db.services.compilation_service import dataset
from api.db.services.file_commit_service import CommitError
from api.db.services.llm_service import llm_bundle_scope
from common.misc_utils import thread_pool_exec
from core.utils.compilation_index import CompilationIndex

router = APIRouter(prefix="/datasets/{dataset_id}/compilation", route_class=CommitRoute)


async def _publication(db: DB, kb: Read) -> list[dict[str, Any]]:
    active = set(await db.scalars(select(Document.id).where(Document.kb_id == kb.id, Document.status == "1")))
    query = (
        select(CompilationRow.id, CompilationRow.doc_id, CompilationRow.payload)
        .where(
            CompilationRow.tenant_id == kb.tenant_id,
            CompilationRow.kb_id == kb.id,
            ((CompilationRow.domain == "wiki") & (CompilationRow.kind == "wiki_page")) | ((CompilationRow.domain == "structure") & CompilationRow.doc_id.in_(active)),
        )
        .order_by(CompilationRow.id)
    )
    visible = []
    for row_id, doc_id, value in (await db.execute(query)).tuples():
        if value.get("id") != row_id or value.get("doc_id") != doc_id or value.get("kb_id") != kb.id or value.get("tenant_id", kb.tenant_id) != kb.tenant_id:
            raise CommitError(409, "Invalid publication scope")
        if not set(value.get("source_doc_ids") or []) <= active:
            continue
        visible.append(value)
    return visible


@router.get("/search")
async def search_compilation(db: DB, kb: Read, user: User, response: Response, q: str = Query(min_length=1, max_length=2048), limit: int = Query(10, ge=1, le=100)) -> dict[str, Any]:
    response.headers["Cache-Control"] = "private, no-store"
    if not q.strip():
        raise CommitError(400, "Empty query")
    rows = await _publication(db, kb)
    if not rows:
        return success({"items": []})

    async def ensure_current() -> None:
        if not await dataset(db, kb.id, user) or rows != await _publication(db, kb):
            raise CommitError(409, "Publication changed. Please refresh.")

    index = CompilationIndex(kb.tenant_id, kb.id, kb.name)
    model_id = kb.tenant_embd_id or kb.embd_id
    try:
        async with llm_bundle_scope():
            model = (
                await tenant_model_service.build_named_bundle_async(kb.tenant_id, "embedding", model_id)
                if model_id
                else await tenant_model_service.build_default_bundle_async(kb.tenant_id, "embedding")
            )
            vector, _ = await thread_pool_exec(model.encode_queries, q.strip())
        await ensure_current()
        ranked = await thread_pool_exec(index.rank, rows, [float(x) for x in vector], limit)
        docs = await thread_pool_exec(index.read, ranked)
    except CommitError:
        raise
    except Exception as error:
        await ensure_current()
        raise CommitError(503, "Publication search unavailable") from error
    await ensure_current()
    selected = {row["id"]: row["doc_id"] for row in rows}
    if len(ranked) != len(docs) or any(
        match.get("id") != row.get("id") or row.get("doc_id") != selected.get(match.get("id")) or row.get("kb_id") != kb.id or row.get("tenant_id", kb.tenant_id) != kb.tenant_id
        for match, row in zip(ranked, docs, strict=True)
    ):
        raise CommitError(409, "Invalid search scope")
    items = [
        {
            "id": row["id"],
            "compile_kwd": row["compile_kwd"],
            "title": row.get("title_kwd") or row.get("template_name") or row["compile_kwd"],
            "content": json.loads(row["content_with_weight"])["description"]
            if row.get("type_kwd") == "nav_doc"
            else row.get("content_with_weight", "")
            if row["compile_kwd"] == "essence"
            else row.get("content_with_weight", "")[:4096],
            "score": match["_score"],
            "doc_id": row.get("doc_id") or "",
            "source_chunk_ids": row.get("source_chunk_ids") or [],
            "slug_kwd": row.get("slug_kwd") or "",
            "page_type_kwd": row.get("page_type_kwd") or "",
        }
        for row, match in zip(docs, ranked, strict=True)
    ]
    return success({"items": items})
