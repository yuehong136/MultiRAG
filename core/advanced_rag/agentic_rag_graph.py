"""Fixed graph edges run in the request's event loop.

The owning dialog service performs formalize_question (metadata, rewrites)
and formalize_answer (single-pass generation, citations, streaming and TTS).
No new graph runtime, second generation or global logging hook is needed.
"""

from .agentic_rag import RAGTools
from .harness.orchestrator import orchestrator_loop
from .harness.planner import planner_node
from .harness.route import route_node


async def run_agentic_rag(tools: RAGTools, question: str, query: str) -> None:
    await tools.progress("Searching sources.")
    route = await route_node(question, tools)
    if route.requires_decomposition:
        tools.merge(tools.kbinfos, await tools._retrieve_information(query))
        await tools.progress("Planning follow-up searches.")
    plan = await planner_node(query, route, tools)
    await orchestrator_loop(tools, query, route, plan)
