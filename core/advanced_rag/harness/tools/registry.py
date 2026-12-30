"""One allow-list supplies native model schemas and the JSON action loop."""

from collections.abc import Callable

from ..types import Row
from . import exploration, inspector, navigation, search

TOPIC_TOOLS = frozenset({"dataset_navigation_by_tree", "ontology_navigate", "mindmap_navigate"})

SEARCH = {
    "hybrid_search": (search.hybrid_search, "Search authorized documents using the assistant's configured search mode."),
    "bm25_search": (search.bm25_search, "Locate an exact term or identifier."),
    "vector_search": (search.vector_search, "Find semantically related passages."),
    "web_search": (search.web_search, "Read public search results for the original user question."),
    "structured_query": (search.structured_query, "Locate sources in a configured table using a natural language question."),
    "dataset_navigation_by_tree": (navigation.dataset_navigation_by_tree, "Use the dataset tree to select documents for subsequent searches on this claim."),
    "ontology_navigate": (navigation.ontology_navigate, "Follow the document ontology, table of contents or page index to relevant passages."),
    "mindmap_navigate": (navigation.mindmap_navigate, "Locate source material for a concept in a compiled mind map."),
    "graph_explore": (exploration.graph_explore, "Find entities or relationships in published knowledge graphs."),
    "wiki_query": (exploration.wiki_query, "Search published wiki titles and page text by query and keywords, then read the matching original sources."),
}
INSPECT: dict[str, tuple[Callable[..., list[Row]], str, tuple[str, ...]]] = {
    "inspector_open_context": (inspector.open_context, "Check surrounding retrieved excerpts from this document.", ("chunk_id",)),
    "inspector_compare": (inspector.compare_sources, "Compare cited excerpts from known sources.", ("chunk_ids",)),
    "inspector_grep_within": (inspector.grep_within, "Find literal keywords in retrieved excerpts of this document.", ("doc_id", "pattern")),
    "inspector_request_adjacent": (inspector.request_adjacent, "Read previous or next available excerpts.", ("chunk_id", "direction")),
}


def get_function_schemas(names: tuple[str, ...]) -> list[Row]:
    schemas = []
    for name in names:
        description = SEARCH[name][1] if name in SEARCH else INSPECT[name][1]
        fields = ("topic" if name in TOPIC_TOOLS else "query",) if name in SEARCH else INSPECT[name][2]
        props: Row = {field: {"type": "string"} for field in fields}
        if name in SEARCH:
            props["keywords"] = {"type": "string", "description": "Optional terms separated by commas or spaces."}
        if "chunk_ids" in props:
            props["chunk_ids"] = {"type": "array", "items": {"type": "string"}, "maxItems": 8}
        if "direction" in props:
            props["direction"]["enum"] = ["previous", "next"]
        params = {"type": "object", "properties": props, "required": list(fields), "additionalProperties": False}
        schemas.append({"type": "function", "function": {"name": name, "description": description, "parameters": params}})
    return schemas
