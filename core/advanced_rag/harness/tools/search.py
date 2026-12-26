"""Read-only searches. The caller fixes every tenant, dataset and filter."""

from __future__ import annotations

from ...agentic_rag import RAGTools
from ..types import Row


def _narrow_by_keywords(chunks: list[Row], keywords: str) -> list[Row]:
    # Keep the original chunk (including tables, markup and citation offsets).
    terms = [term.strip().casefold() for term in keywords.split(",") if term.strip()][:8]
    return [c for c in chunks if any(term in (c.get("content_with_weight") or c.get("text") or "").casefold() for term in terms)]


def _narrow_result(result: Row, keywords: str) -> Row:
    if not keywords:
        return result
    chunks = _narrow_by_keywords(result.get("chunks", []), ",".join(keywords.split()))
    ids = {chunk["doc_id"] for chunk in chunks}
    return {**result, "chunks": chunks, "doc_aggs": [doc for doc in result.get("doc_aggs", []) if doc["doc_id"] in ids], "total": len(chunks)}


async def hybrid_search(tools: RAGTools, query: str, keywords: str = "") -> Row:
    return _narrow_result(await tools.lookup(f"{query} {keywords}".strip()), keywords)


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
    table = await tools.sql(question=query)
    if not table:
        return {"chunks": [], "doc_aggs": []}
    # Resolve referenced rows to original citable chunks, never manufacture
    # chunk IDs for an aggregate or forward SQL / the model's own answer.
    docs = [c["doc_id"] for c in table.get("reference", {}).get("chunks", []) if c.get("doc_id") and c.get("kb_id") in tools.kb_ids]
    return await tools.lookup(query, docs=docs)
