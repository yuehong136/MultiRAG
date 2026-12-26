from __future__ import annotations

import json
from typing import Any

from ..agentic_rag import RAGTools
from .prompts.route_prompt import ROUTE_PROMPT
from .types import RouteDecision


def _extract_json(text: str) -> dict[str, Any]:
    """Only a single object can authorize actions. Reject prose and trailing calls."""
    text = text.rsplit("</think>", 1)[-1].strip()
    if text.startswith("```") and text.endswith("```"):
        text = text[3:-3].strip().removeprefix("json").strip()
    if not text.startswith("{") or len(text) > 32768:
        return {}
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


async def route_node(question: str, tools: RAGTools) -> RouteDecision:
    if tools.mode.execution_strategy == "direct_search":
        return RouteDecision("factual", False)
    raw = _extract_json(await tools.ask(ROUTE_PROMPT, {"question": question, "history": tools.history}))
    kind = raw.get("question_type")
    if kind not in ("factual", "comparative", "procedural", "exploratory", "summarization"):
        kind = "factual"
    hint = raw.get("suggests_compilation")
    return RouteDecision(kind, raw.get("requires_decomposition") is True, hint if hint in ("toc", "graph", "page_index", "mindmap", "wiki") else "")
