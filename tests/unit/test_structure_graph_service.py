"""Read budgets, graph focus and publication boundaries independent of an engine."""

from typing import Any
from unittest.mock import Mock

import pytest

from api.db.services import structure_graph_service as graphs

Data = dict[str, Any]


def _bucket(count: int, edges: list[tuple[int, int]] | None = None, *, kind: str = "knowledge_graph", aggregate: bool = False) -> graphs.Bucket:
    nodes = [{"name": f"Star-{i}", "mention_count": i + 1} for i in range(count)]
    links = [{"from": f"Star-{a}", "to": f"Star-{b}"} for a, b in edges or []]
    return graphs.Bucket("template", kind, "Stars", [], nodes, links, aggregate)


def _render(group: graphs.Bucket, focus: str = "") -> Data:
    value = graphs._render(Mock(spec=graphs.CompilationIndex), group, focus)
    assert value is not None
    return value


def test_threshold_ranked_overview_and_independent_keyword_focus() -> None:
    assert len(_render(_bucket(1023))["entities"]) == 1023
    assert len(_render(_bucket(1024, kind="raptor"))["entities"]) == 1024
    bucket = _bucket(1024)
    assert {r["name"] for r in _render(bucket)["entities"]} == {f"Star-{i}" for i in range(768, 1024)}
    bucket.entities[0]["aliases"] = ["Pole"]
    bucket.entities[-1]["aliases"] = ["star-0"]
    assert graphs.lexical_focus([bucket], "star-0") == ("template", "star-0")
    assert graphs.lexical_focus([bucket], "pole") == ("template", "star-0")
    assert graphs.lexical_focus([bucket], "unresolved") is None
    assert _render(bucket, "star-0")["entities"] == [bucket.entities[0]]


def test_one_hop_directions_self_loops_and_expansion_budget() -> None:
    group = _bucket(6, [(0, 1), (2, 1), (1, 3), (3, 4), (1, 1), (1, 12)])
    focused = _render(group, "star-1")
    assert len(focused["relations"]) == 3
    assert focused["entities"] == group.entities[:4]
    hub = _bucket(5001, [(5000, i) for i in range(5000)])
    for query in ("", "star-5000"):
        sampled = _render(hub, query)
        assert len(sampled["relations"]) == 4096
        keys = {row["name"] for row in sampled["entities"]}
        assert all(edge["to"] in keys and edge["from"] in keys for edge in sampled["relations"])


def test_ordered_ancestors_and_mindmap_pruning() -> None:
    group = _bucket(5, [(0, 1), (1, 2), (1, 3), (2, 0)], kind="page_index")
    focused = _render(group, "star-2")
    assert focused["entities"] == group.entities[:3]
    assert len(focused["relations"]) == 2
    mind_map = _bucket(4, [(0, 1), (1, 1), (2, 99)], kind="mind_map", aggregate=True)
    assert _render(mind_map)["entities"] == mind_map.entities[:2]
    assert graphs._render(Mock(spec=graphs.CompilationIndex), mind_map, "star-3") is None


def test_mismatched_source_or_template_cannot_seed_entity_search() -> None:
    index = Mock(spec=graphs.CompilationIndex, kb_id="kb", tenant_id="tenant")
    row = {"id": "a", "doc_id": "doc", "compilation_template_ids": ["template"], "knowledge_graph_kwd": "entity", "compile_kwd": "hypergraph"}
    for wrong in ({"kb_id": "other"}, {"tenant_id": "other"}, {"compilation_template_ids": ["sibling"]}):
        with pytest.raises(PermissionError):
            graphs.prepare(index, [], {"template": [{**row, **wrong}]}, {}, False, True)
    index.read.assert_not_called()
    index.read.return_value = [{**row, "doc_id": "other"}]
    with pytest.raises(PermissionError):
        graphs._read(index, [row])


def test_wiki_overview_and_search_caps_omit_islands_and_dangling_links() -> None:
    index = Mock(spec=graphs.CompilationIndex, kb_id="kb", tenant_id="tenant")
    index.read.side_effect = lambda rows: rows
    pages = [{"id": str(i), "slug_kwd": f"concept/{i}", "title_kwd": f"entry-{i}", "page_type_kwd": "concept", "outlinks_kwd": [f"concept/{i + 1}", "absent"]} for i in range(1200)]
    for count, expected in [(None, 512), (0, 0), (64, 64), (128, 128), (99999, 1024), (1, 0)]:
        index.read.reset_mock()
        result = graphs.wiki_graph(index, pages, "", "", count)
        assert max(len(call.args[0]) for call in index.read.call_args_list) == max(1, expected)
        assert len(result["entities"]) == expected
        assert len(result["relations"]) == max(expected - 1, 0)
        if expected:
            assert result["entities"][0]["slug"] == "0"
            assert result["relations"][0] == {"from_type": "concept", "from": "0", "to_type": "concept", "to": "1"}
    assert [n["name"] for n in graphs.wiki_graph(index, pages, "", "entry-1198", 2)["entities"]] == ["entry-1198", "entry-1199"]
