"""Fixed graph edges run in the request's event loop.

The owning dialog service performs formalize_question (metadata, rewrites)
and formalize_answer (single-pass generation, citations, streaming and TTS).
No new graph runtime, second generation or global logging hook is needed.
"""

import logging

from .agentic_rag import RAGTools
from .harness.orchestrator import orchestrator_loop
from .harness.planner import planner_node
from .harness.route import route_node
from .think_log import Stage

_LOG = logging.getLogger(__name__)


async def run_agentic_rag(tools: RAGTools, question: str, query: str) -> None:
    await tools.progress(Stage.STARTED)
    if tools.mode.execution_strategy != "direct_search":
        await tools.progress(Stage.ROUTE)
    route = await route_node(question, tools)
    if route.requires_decomposition:
        await tools.progress(Stage.PRELIMINARY)
        tools.merge(tools.kbinfos, await tools._retrieve_information(query))
    plan = await planner_node(query, route, tools)
    await orchestrator_loop(tools, query, route, plan)
    _LOG.info("[Agentic RAG] Research gathered %d passages.", len(tools.kbinfos["chunks"]))
    if not tools.kbinfos["chunks"]:
        await tools.progress(Stage.EMPTY)
    elif tools.outcome == "sufficient":
        await tools.progress(Stage.READY)
    else:
        await tools.progress(Stage.PARTIAL)
