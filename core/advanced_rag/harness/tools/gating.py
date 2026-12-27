from __future__ import annotations

from ...agentic_rag import RAGTools
from .navigation import NAVIGATION_KINDS
from .registry import INSPECT


def get_gated_tools(tools: RAGTools, has_evidence: bool, *, has_claim: bool = False) -> tuple[str, ...]:
    kinds = {row["compile_kwd"] for rows in tools.compilation.values() for row in rows}

    def available(name: str) -> bool:
        if name == "web_search":
            return tools.has_web
        if name in INSPECT:
            return has_evidence
        if name == "dataset_navigation_by_tree" and not has_claim:
            return False
        if name in NAVIGATION_KINDS:
            return not kinds.isdisjoint(NAVIGATION_KINDS[name])
        if name == "structured_query":
            return tools.sql is not None
        if name == "vector_search":
            return tools.embed_mdl is not None
        return bool(tools.kb_ids)

    return tuple(name for name in tools.mode.available_tools if available(name))
