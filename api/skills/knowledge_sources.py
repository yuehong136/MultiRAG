"""Live authorisation and provenance for personal methods made from published knowledge trees."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import CompilationRow, Document, Knowledgebase, UserTenant
from api.db.services.compilation_service import document_mark
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.db.services.studio_store import Actor
from api.skills.knowledge_rules import Fragment, MethodDraft, normalized
from api.skills.usage import Json, checksum, enabled, missing, stale
from common import settings
from common.constants import TaskStatus
from core.nlp import search
from core.utils.compilation_index import CompilationIndex


def require(actor: Actor) -> None:
    if not enabled(actor.tenant_id, "knowledge"):
        raise missing()


@dataclass(frozen=True, slots=True)
class Origin:
    kb: str
    name: str
    node: str
    label: str
    build: str
    documents: dict[str, str]
    source: str
    current: bool

    def describe(self) -> Json:
        return {
            "id": self.node,
            "label": self.label,
            "dataset_id": self.kb,
            "build": self.build,
            "source": self.source,
            "current": self.current,
            "documents": [{"id": key, "name": value} for key, value in self.documents.items()],
        }

    def checks(self, draft: MethodDraft) -> None:
        if not self.current:
            raise stale()
        if any(r.source.document not in self.documents for r in draft.checks):
            raise missing()


def _materialize(tenant: str, kb: str, name: str, row: Json) -> Json:
    if not row.get("parts"):
        return row
    try:
        return CompilationIndex(tenant, kb, name).read([row])[0]
    except (KeyError, ValueError, IndexError):
        raise stale() from None


async def origin(db: AsyncSession, actor: Actor, kb_id: str, node_id: str, *, lock: bool = False) -> Origin:
    """Check every contributing document, including sources the author did not cite."""
    require(actor)
    tenant, user = actor.tenant_id, actor.owner_id
    auth = select(Knowledgebase).where(Knowledgebase.id == kb_id, Knowledgebase.tenant_id == tenant, KnowledgebaseService._visibility_and_status_filter(user)).execution_options(populate_existing=True)
    kb = await db.scalar(auth)
    if not kb:
        raise missing()
    stmt = select(CompilationRow.payload).where(CompilationRow.tenant_id == tenant, CompilationRow.kb_id == kb_id, CompilationRow.domain == "skill")
    manifest = await db.scalar(stmt.where(CompilationRow.kind == "skill", CompilationRow.id == node_id))
    root = await db.scalar(stmt.where(CompilationRow.kind == "skill_all"))
    if not manifest or not root:
        raise missing()
    node = await asyncio.to_thread(_materialize, tenant, kb_id, kb.name, manifest)
    ids = node.get("source_doc_ids")
    if (
        node.get("id") != node_id
        or node.get("kb_id") != kb_id
        or node.get("compile_kwd") != "skill"
        or not node.get("skill_kwd")
        or not isinstance(ids, list)
        or not ids
        or not all(isinstance(d, str) and len(d) == 32 for d in ids)
    ):
        raise missing()
    keys = sorted(set(ids))
    docs = (
        select(Document)
        .where(Document.kb_id == kb_id, Document.id.in_(keys), Document.status == "1", Document.run == TaskStatus.DONE.value)
        .order_by(Document.id)
        .execution_options(populate_existing=True)
    )
    values = list(await db.scalars(docs.with_for_update(read=True) if lock else docs))
    if [d.id for d in values] != keys:
        raise missing()
    if lock:
        # Document -> dataset is also the compilation publisher's lock order.
        if not await db.scalar(select(UserTenant.id).where(UserTenant.user_id == user, UserTenant.tenant_id == tenant, UserTenant.status == "1").with_for_update(read=True)):
            raise missing()
        auth = auth.with_for_update(read=True)
    if not await db.scalar(auth):
        raise missing()
    if manifest != await db.scalar(stmt.where(CompilationRow.kind == "skill", CompilationRow.id == node_id)) or root != await db.scalar(stmt.where(CompilationRow.kind == "skill_all")):
        raise stale()
    marks = {d.id: document_mark(d) for d in values}
    published = root.get("method_generation")
    # Pre-existing manifests have immutable part IDs but no worker-issued document marks.
    # They can only be used with fresh, direct chunk citations and an explicit trial.
    build = published["build"] if published else checksum({"root": root})[:32]
    current = not published or all(published["documents"].get(i) == marks[i] for i in keys)
    stamp = checksum({"tenant": tenant, "kb": kb_id, "build": build, "documents": marks, "node": manifest})
    return Origin(kb_id, kb.name, node_id, node["skill_kwd"], build, {d.id: d.name or d.id for d in values}, stamp, current)


def _extract(raw: Json | None, kb: str, doc: str, cid: str) -> str | None:
    if (
        not raw
        or raw.get("id", cid) != cid
        or raw.get("doc_id", raw.get("document_id")) != doc
        or raw.get("kb_id", raw.get("dataset_id")) not in (kb, [kb])
        or raw.get("available_int", 1) != 1
        or raw.get("removed_kwd") not in (None, "", "N")
        or any(raw.get(k) for k in ("compile_kwd", "knowledge_graph_kwd", "raptor_kwd", "toc_kwd"))
    ):
        return None
    value = raw.get("content_with_weight")
    return value if isinstance(value, str) and value.strip() else None


def _lookup(tenant: str, src: Origin, doc: str, cid: str) -> str:
    data = settings.docStoreConn.get(cid, search.index_name(tenant, [src.name]), [src.kb])
    text = _extract(data, src.kb, doc, cid)
    if text is None:
        raise missing()
    return text


def _fragment(doc: str, cid: str, value: str) -> Json:
    key = Fragment(document=doc, chunk=cid, digest=checksum({"content": value}))
    return {"source": key.model_dump(), "excerpt": value[:1800], "truncated": len(value) > 1800}


async def excerpts(actor: Actor, src: Origin, draft: MethodDraft, *, changed: bool = False) -> list[Json]:
    src.checks(draft)
    loaded: dict[tuple[str, str], Json] = {}
    result = []
    for check in draft.checks:
        part = check.source
        key = part.document, part.chunk
        if key not in loaded:
            raw = await asyncio.to_thread(_lookup, actor.tenant_id, src, *key)
            loaded[key] = _fragment(*key, raw)
        item = loaded[key]
        if not changed and item["source"]["digest"] != part.digest:
            raise stale()
        result.append(item)
    return result


async def fragments(db: AsyncSession, actor: Actor, kb: str, node: str, doc: str, page: int, query: str) -> Json:
    src = await origin(db, actor, kb, node)
    if doc not in src.documents:
        raise missing()
    # Tokenized matches can miss short Chinese terms, especially in an unindexed
    # edit. Scan only a single, bounded page when the entire document fits.
    needle = normalized(query)
    params: dict[str, Any] = {
        "doc_ids": [doc],
        "available_int": 1,
        "fields": ["doc_id", "kb_id", "available_int", "removed_kwd", "compile_kwd", "knowledge_graph_kwd", "raptor_kwd", "toc_kwd", "content_with_weight"],
    }

    async def read(number: int, size: int, question: str) -> Any:
        return await settings.retriever.search(
            {**params, "page": number, "size": size, "question": question, "sort": not question},
            search.index_name(actor.tenant_id, [src.name]),
            [kb],
            emb_mdl=None,
            highlight=False,
        )

    hits = await read(1, 32, "") if needle else await read(page, 8, "")
    literal = bool(needle) and hits.total <= 32 and len(hits.ids) == hits.total
    if needle and not literal:
        hits = await read(page, 8, query)
    items = []
    for cid in hits.ids:
        value = _extract(hits.field[cid], kb, doc, cid)
        if value and (not literal or needle in normalized(value)):
            items.append(_fragment(doc, cid, value))
    total = len(items) if literal else hits.total
    if literal:
        items = items[(page - 1) * 8 : page * 8]
    if src.source != (await origin(db, actor, kb, node, lock=True)).source:
        raise stale()
    return {"source": src.source, "items": items, "more": page * 8 < total}
