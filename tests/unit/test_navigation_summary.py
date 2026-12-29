"""A tree root and a page index contribute at most one navigation leaf."""

import asyncio
import json
from typing import Any

import pytest

from core.svr import knowledge_compilation as compiler
from core.utils.compilation_store import CompilationStore


@pytest.mark.parametrize("root", ["Root summary", ""])
def test_tree_precedes_page_index(monkeypatch: pytest.MonkeyPatch, root: str) -> None:
    rows = [
        {
            "id": key,
            "compilation_template_ids": [key],
            "knowledge_graph_kwd": "graph",
            "content_with_weight": json.dumps({"entities": [{"name": key, "description": "overview", "source_chunk_ids": ["source"]}], "relations": []}),
        }
        for key in ("first", "second")
    ]
    store = CompilationStore("tenant", "dataset", [], rows)
    source: dict[str, Any] = {
        "id": "doc",
        "templates": [{"kind": "page_index", "name": key, "config": {}, "id": key} for key in ("second", "first")],
        "chunks": [{"id": "source", "content_with_weight": "text"}],
    }

    async def prepared(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(compiler, "run_structure_compile_over_batches", prepared)
    monkeypatch.setattr(compiler, "has_canceled", lambda _: False)

    async def run() -> None:
        await compiler.tree_derivatives(store, source, {"title": root}, "tree", False, None)
        if root:
            await compiler.tree_derivatives(store, source, {"title": "later"}, "tree-two", False, None)
        await compiler.compile_structure(store, source, {"id": "job", "language": "English"}, {"first": None, "second": None}, None)

    asyncio.run(run())
    if root:
        assert source["navigation"] == ("tree", "Root summary")
        assert "navigation_templates" not in source
    else:
        assert source["navigation"] == ("second", "second: overview\n\nfirst: overview")
        assert source["navigation_templates"] == ["second", "first"]
