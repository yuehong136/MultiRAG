from __future__ import annotations

from typing import Any

from ..agentic_rag import RAGTools
from .planner import short_text
from .prompts.sufficiency_prompt import SUFFICIENCY
from .route import _extract_json
from .types import SufficiencyVerdict, WorkflowPlan


def _indices(value: Any, limit: int) -> set[int]:
    return {n for n in value if type(n) is int and 0 <= n < limit} if isinstance(value, list) else set()


async def compute_fusion_score(question: str, plan: WorkflowPlan, tools: RAGTools) -> SufficiencyVerdict:
    evidence = tools.excerpts()
    if not evidence:
        return SufficiencyVerdict("insufficient")
    claims = [claim.question for claim in plan.claims]
    reply = await tools.ask(SUFFICIENCY, {"question": question, "claims": claims, "evidence": evidence})
    raw = _extract_json(reply)
    supported = _indices(raw.get("supported"), len(claims))
    sources = _indices(raw.get("evidence"), len(evidence))
    missing = raw.get("missing")
    queries = tuple(dict.fromkeys(q for item in missing if (q := short_text(item))))[: tools.mode.max_claims] if isinstance(missing, list) else ()
    # A confident unsupported verdict must never promote a hallucinated ID.
    score = len(supported) / len(claims) if sources else 0.0
    if score >= tools.mode.sufficiency_threshold and not queries and len(supported) == len(claims):
        return SufficiencyVerdict("sufficient")
    if raw and sources and not queries:
        queries = tuple(c.query for i, c in enumerate(plan.claims) if i not in supported)
    return SufficiencyVerdict("partial" if score >= tools.mode.partial_threshold else "insufficient", queries)
