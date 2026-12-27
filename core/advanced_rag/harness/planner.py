from __future__ import annotations

from typing import Any

from ..agentic_rag import RAGTools
from ..think_log import Stage
from .prompts.decompose_prompts import DECOMPOSE
from .route import _extract_json
from .types import ClaimTarget, RouteDecision, WorkflowPlan


def short_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) and len(value) <= 1024 else ""


async def planner_node(question: str, route: RouteDecision, tools: RAGTools, missing: tuple[str, ...] = ()) -> WorkflowPlan:
    direct = WorkflowPlan((ClaimTarget(question, question),))
    if not route.requires_decomposition and not missing:
        return direct
    await tools.progress(Stage.PLAN)
    payload = {
        "question": question,
        "question_type": route.question_type,
        "history": tools.history,
        "max_claims": tools.mode.max_claims,
        "missing": missing,
        "evidence": tools.excerpts(),
    }
    raw = _extract_json(await tools.ask(DECOMPOSE, payload))
    claims = raw.get("claims")
    if not isinstance(claims, list):
        return direct
    selected: dict[str, ClaimTarget] = {}
    for item in claims:
        if not isinstance(item, dict):
            continue
        query = short_text(item.get("query")) or short_text(item.get("question"))
        if query:
            selected.setdefault(query.casefold(), ClaimTarget(short_text(item.get("question")) or query, query))
        if len(selected) == tools.mode.max_claims:
            break
    return WorkflowPlan(tuple(selected.values())) if selected else direct
