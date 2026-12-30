"""Read-only searches. The caller fixes every tenant, dataset and filter."""

from __future__ import annotations

import asyncio
import re

from common.asyncio_utils import finish_owned_work

from ...agentic_rag import RAGTools, _kb_id
from ..types import Row


def _narrow_by_keywords(chunks: list[Row], keywords: str) -> list[Row]:
    # Keep the original chunk (including tables, markup and citation offsets).
    terms = [" ".join(term.casefold().split()) for term in re.split(r"[,，;；、\n]+", keywords) if term.strip()][:8]
    if not terms:
        return chunks
    selected = []
    for chunk in chunks:
        text = chunk.get("content_with_weight") or chunk.get("text")
        if not isinstance(text, str):
            continue
        preview = " ".join(text.casefold().split())
        if any(term in preview for term in terms):
            selected.append(chunk)
    return selected


def _narrow_result(result: Row, keywords: str) -> Row:
    if not keywords:
        return result
    chunks = _narrow_by_keywords(result.get("chunks", []), keywords)
    ids = {(_kb_id(chunk), chunk["doc_id"]) for chunk in chunks}
    docs = {doc_id for _, doc_id in ids}
    groups = [doc for doc in result.get("doc_aggs", []) if ((_kb_id(doc), doc["doc_id"]) in ids if _kb_id(doc) else doc["doc_id"] in docs)]
    return {**result, "chunks": chunks, "doc_aggs": groups, "total": len(chunks)}


async def hybrid_search(tools: RAGTools, query: str, keywords: str = "", *, use_compiled: bool = False) -> Row:
    text = f"{query} {keywords}".strip()
    result = _narrow_result(await tools.lookup(text), keywords)
    if use_compiled and result["chunks"] and any(tools.compilation.values()):
        await _expand_with_compiled(tools, text, result)
    return result


async def _expand_with_compiled(tools: RAGTools, query: str, result: Row) -> None:
    from .navigation import compiled_sources

    # Consult the immutable publication off-loop, then resolve each reference
    # through the caller's own reader, filter and document restrictions.
    batches = await finish_owned_work(asyncio.to_thread(compiled_sources, tools, query))
    seen = {(_kb_id(c), c["doc_id"], c["chunk_id"]) for c in result["chunks"]}
    for batch in batches:
        remaining = 5
        for source in batch:
            if not remaining or len(seen) >= 128:
                break
            ids = [cid for cid in source.ids or [] if any((source.kb, doc, cid) not in seen for doc in source.docs)]
            if not ids:
                continue
            found = await tools.lookup(query, kb=source.kb, docs=source.docs, chunk_ids=ids[:remaining])
            added = []
            for chunk in found["chunks"]:
                key = (_kb_id(chunk), chunk["doc_id"], chunk["chunk_id"])
                if key not in seen and remaining and len(seen) < 128:
                    seen.add(key)
                    added.append(chunk)
                    remaining -= 1
            matched = {chunk["doc_id"] for chunk in added}
            tools.merge(result, {"chunks": added, "total": len(added), "doc_aggs": [doc for doc in found["doc_aggs"] if doc["doc_id"] in matched]})


async def vector_search(tools: RAGTools, query: str, keywords: str = "") -> Row:
    return _narrow_result(await tools.lookup(f"{query} {keywords}".strip(), mode="dense"), keywords)


async def bm25_search(tools: RAGTools, query: str, keywords: str = "") -> Row:
    return _narrow_result(await tools.lookup(f"{query} {keywords}".strip(), mode="sparse"), keywords)


async def web_search(tools: RAGTools, query: str, keywords: str = "") -> Row:
    # Do not send document excerpts, an agent rewrite, or conversation history
    # to a public search provider. The opt-in covers this user's query only.
    return _narrow_result(await tools.web(), keywords)


async def structured_query(tools: RAGTools, query: str, keywords: str = "") -> Row:
    # The SQL translator consumes the question, not prose keywords.
    if tools.sql is None:
        raise PermissionError("Structured search unavailable")
    table = await tools.sql(question=query, doc_ids=None if tools.doc_ids is None else list(tools.doc_ids))
    if not table:
        return {"chunks": [], "doc_aggs": []}
    # Resolve referenced rows to original citable chunks, never manufacture
    # chunk IDs for an aggregate or forward SQL / the model's own answer.
    docs = [c["doc_id"] for c in table.get("reference", {}).get("chunks", []) if c.get("doc_id") and c.get("kb_id") in tools.kb_ids]
    return await tools.lookup(query, docs=docs)
