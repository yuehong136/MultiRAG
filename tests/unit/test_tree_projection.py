"""Source preserving tree projection independent of model quality."""

from unittest.mock import AsyncMock

import pytest

from common.exceptions import TaskCanceledException
from core.advanced_rag.knowlege_compile import tree_projection as projector
from core.svr.knowledge_compilation import tree_graph


async def test_unary_chain_sources_and_reserved_titles(monkeypatch: pytest.MonkeyPatch) -> None:
    rewrite = AsyncMock()
    monkeypatch.setattr(projector, "gen_json", rewrite)
    raw = {
        "title": "same",
        "children": [
            {"title": "same", "children": [{"title": "leaf", "description": "body", "source_chunk_ids": ["a", "b"]}], "source_chunk_ids": ["c", "a"]},
            {"title": "same (2)"},
            {"title": "same"},
        ],
    }
    raw["description"] = "same\n\nleaf\n\nbody"
    raw["children"][2]["description"] = raw["description"]
    root = await projector.project_tree(raw, None)
    assert "children" in raw["children"][0] and "children" not in root["children"][0]
    assert root["children"][0]["description"] == raw["description"]
    graph = tree_graph(root)
    assert graph["entities"][1]["source_chunk_ids"] == ["c", "a", "b"]
    assert [entity["name"] for entity in graph["entities"]] == ["same", "same (3)", "same (2)", "same (4)"]
    assert len(graph["relations"]) == 3 and all(edge["from"] != edge["to"] for edge in graph["relations"])
    rewrite.assert_not_awaited()


async def test_only_distinct_descriptions_enable_rewrite(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = {"title": "root", "children": [{"title": "A", "description": "x"}, {"title": "A", "description": "y"}, {"title": "B"}]}
    rewrite = AsyncMock(return_value=[{"id": "0.0", "name": " X "}, {"id": "0.1", "name": "X"}, {"id": "0.1", "name": "B"}, {"id": "0", "name": "bad"}])
    monkeypatch.setattr(projector, "gen_json", rewrite)
    root = await projector.project_tree(raw, None)
    rewrite.assert_awaited_once()
    assert [entity["name"] for entity in tree_graph(root)["entities"]] == ["root", "X", "A", "B"]
    rewrite.side_effect = TimeoutError()
    fallback = await projector.project_tree(raw, None)
    assert [item["title"] for item in fallback["children"]] == ["A", "A (2)", "B"]
    rewrite.side_effect = TaskCanceledException("cancel")
    with pytest.raises(TaskCanceledException):
        await projector.project_tree(raw, None)
