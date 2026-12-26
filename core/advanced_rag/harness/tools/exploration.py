from __future__ import annotations

from ...agentic_rag import RAGTools
from ..types import Row
from .navigation import navigate


async def graph_explore(tools: RAGTools, query: str, keywords: str = "") -> Row:
    return await navigate(tools, "graph_explore", query, keywords)


async def wiki_query(tools: RAGTools, query: str, keywords: str = "") -> Row:
    return await navigate(tools, "wiki_query", query, keywords)
