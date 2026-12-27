"""Request-local search progress shared by INFO logs and the retrieval stream.

Never forward arbitrary log records. A question, a tool argument or a model's
private reasoning can be present even in a bracket-prefixed INFO message.
Only these fixed messages and the orchestrator's own counts are public.
"""

import logging
from collections.abc import Awaitable, Callable
from enum import Enum

Progress = Callable[[str], Awaitable[None]]
START = "<START_DEEP_RESEARCH>"
END = "<END_DEEP_RESEARCH>"
_LOG = logging.getLogger(__name__)


class Stage(Enum):
    STARTED = "[Agentic RAG] Searching sources."
    ROUTE = "[Formalizing the question] Choosing a search strategy."
    PRELIMINARY = "[Preliminary search] Looking for initial evidence."
    PLAN = "[Planner] Planning follow-up searches."
    DIRECT = "[Direct search] Looking for matching passages."
    TARGETS = "[Orchestrator] Checking {count} search {noun} (round {round_number})."
    CHECK = "[Agentic research] Checking sources and coverage."
    REUSE = "[Agentic research] Reusing earlier results."
    SEARCH = "[Hybrid search] Searching the knowledge base."
    KEYWORDS = "[BM25 search] Searching by keyword."
    VECTOR = "[Vector search] Searching by meaning."
    TABLE = "[Structured search] Checking table data."
    WEB = "[Web search] Searching the web."
    DATASET = "[Dataset navigation] Locating relevant documents."
    CATALOG = "[Catalog navigation] Reading the document outline."
    MINDMAP = "[Mindmap navigation] Following the mind map."
    GRAPH = "[Graph exploration] Following knowledge graph links."
    WIKI = "[Wiki lookup] Checking the compiled wiki."
    CONTEXT = "[Source inspection] Checking nearby passages."
    COMPARE = "[Source inspection] Comparing passages."
    FIND = "[Source inspection] Finding terms in passages."
    LIMIT = "[Agentic research] Research time limit reached. Using available sources."
    READY = "[Composing the answer] Preparing an answer from the sources."
    PARTIAL = "[Composing the answer] Some questions remain unresolved."
    EMPTY = "[Composing the answer] No matching passages found."


TOOL_STAGES = {
    "hybrid_search": Stage.SEARCH,
    "bm25_search": Stage.KEYWORDS,
    "vector_search": Stage.VECTOR,
    "structured_query": Stage.TABLE,
    "web_search": Stage.WEB,
    "dataset_navigation_by_tree": Stage.DATASET,
    "ontology_navigate": Stage.CATALOG,
    "mindmap_navigate": Stage.MINDMAP,
    "graph_explore": Stage.GRAPH,
    "wiki_query": Stage.WIKI,
    "inspector_open_context": Stage.CONTEXT,
    "inspector_request_adjacent": Stage.CONTEXT,
    "inspector_compare": Stage.COMPARE,
    "inspector_grep_within": Stage.FIND,
}


async def emit(callback: Progress | None, stage: Stage, *, count: int = 0, round_number: int = 0) -> None:
    message = stage.value
    if stage is Stage.TARGETS:
        if not (1 <= count <= 99 and 1 <= round_number <= 99):
            raise ValueError("Invalid research progress counters")
        message = message.format(count=count, noun="target" if count == 1 else "targets", round_number=round_number)
    _LOG.info("%s", message)
    if callback is not None:
        await callback(message)
