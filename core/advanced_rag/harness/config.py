from .types import ExecutionStrategy

_SEARCH = ("hybrid_search",)
_RESEARCH = (*_SEARCH, "web_search", "dataset_navigation_by_tree", "ontology_navigate", "graph_explore", "inspector_open_context", "inspector_compare")
_DEEP = (*_RESEARCH, "bm25_search", "vector_search", "structured_query", "mindmap_navigate", "wiki_query", "inspector_grep_within", "inspector_request_adjacent")

# These are retrieval budgets, never provider reasoning-effort values. The
# deadline ends before the final answer begins so long reports can finish.
THINKING_MODES = {
    "low": ExecutionStrategy("low", "direct_search", 1, 1, 0, 1, _SEARCH, 0.85, 0.50, 30),
    "medium": ExecutionStrategy("medium", "decompose_and_search", 3, 3, 0, 1, _SEARCH, 0.75, 0.40, 60),
    "high": ExecutionStrategy("high", "agentic_research", 4, 3, 2, 2, _RESEARCH, 0.65, 0.30, 100),
    "ultra": ExecutionStrategy("ultra", "deep_research", 6, 4, 2, 3, _DEEP, 0.55, 0.20, 150),
}


def get_mode(depth: int) -> ExecutionStrategy:
    if type(depth) is not int or depth not in range(1, 5):
        raise ValueError("Invalid research depth")
    return tuple(THINKING_MODES.values())[depth - 1]
