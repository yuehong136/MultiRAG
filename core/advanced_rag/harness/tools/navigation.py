"""Published compilation manifests guide source retrieval; drafts are invisible."""

from __future__ import annotations

import asyncio

from common.asyncio_utils import finish_owned_work
from core.utils.compilation_index import CompilationIndex

from ...agentic_rag import RAGTools
from ..types import Row
from .search import _narrow_by_keywords

NAVIGATION_KINDS = {
    "catalog_navigate": ("dataset_nav", "tree", "toc", "raptor", "page_index", "pageindex", "timeline"),
    "mindmap_navigate": ("mind_map", "mindmap"),
    "graph_explore": ("knowledge_graph", "hypergraph", "set", "list", "session_graph", "timeline"),
    "wiki_query": ("artifact_page",),
}


def _source_documents(tools: RAGTools, name: str, query: str) -> dict[str, list[str]]:
    ranked: dict[str, list[str]] = {}
    vector: list[float] = []
    # Read the SQL-published generation only. Never combine similarly named
    # entities across template runs or use a collection supplied by the LLM.
    for kb_id, (tenant, kb_name) in tools.bindings.items():
        rows = [row for row in tools.compilation.get(kb_id, ()) if row["compile_kwd"] in NAVIGATION_KINDS[name]]
        if not rows:
            continue
        index = CompilationIndex(tenant, kb_id, kb_name)
        if tools.embed_mdl is not None:
            if not vector:
                encoded, _ = tools.embed_mdl.encode_queries(query)
                vector = [float(v) for v in encoded]
            hits = index.rank(rows, vector, 8)
        else:
            hits = []
        if not hits:
            # Older publications can lack vectors. Only inspect a bounded
            # sample, and match actual terms instead of claiming a dense hit.
            terms = query.casefold().split()[:12]
            hits = [row for row in index.read(rows[:64]) if any(term in str(row.get("content_with_weight", "")).casefold() for term in terms)][:8]
        else:
            hits = index.read(hits)
        for row in hits:
            if row.get("kb_id", kb_id) != kb_id or row.get("tenant_id", tenant) != tenant:
                raise PermissionError("Invalid compilation binding")
            source = row.get("source_doc_ids") or row.get("doc_ids_kwd") or [row.get("doc_id")]
            if isinstance(source, list):
                for doc in source:
                    if isinstance(doc, str) and doc and doc not in ranked.setdefault(kb_id, []):
                        ranked[kb_id].append(doc)
    return ranked


async def navigate(tools: RAGTools, name: str, query: str, keywords: str = "") -> Row:
    if name not in NAVIGATION_KINDS:
        raise ValueError("Unknown navigation tool")
    effective_query = f"{query} {keywords}".strip() if keywords else query
    documents = await finish_owned_work(asyncio.to_thread(_source_documents, tools, name, effective_query))
    result: Row = {"chunks": [], "doc_aggs": [], "total": 0}
    for kb, docs in documents.items():
        tools.merge(result, await tools.lookup(effective_query, kb=kb, docs=docs))
    if keywords:
        result["chunks"] = _narrow_by_keywords(result["chunks"], ",".join(keywords.split()))
        ids = {chunk["doc_id"] for chunk in result["chunks"]}
        result["doc_aggs"] = [doc for doc in result["doc_aggs"] if doc["doc_id"] in ids]
        result["total"] = len(result["chunks"])
    return result


async def catalog_navigate(tools: RAGTools, topic: str, keywords: str = "") -> Row:
    return await navigate(tools, "catalog_navigate", topic, keywords)


async def mindmap_navigate(tools: RAGTools, topic: str, keywords: str = "") -> Row:
    return await navigate(tools, "mindmap_navigate", topic, keywords)
