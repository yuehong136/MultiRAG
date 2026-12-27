"""Dataset structure merges never use entity names as a template or tenant scope."""

import json
from typing import Any

import pytest

from api.db.services import dataset_structure_service as jobs
from core.svr.dataset_structure import merge_graph


def item(doc: str, name: str = "", *, chunks: list[str] | None = None, mode: str = "list", **payload: Any) -> dict[str, Any]:
    return {
        "doc_id": doc,
        "compile_kwd": mode,
        "knowledge_graph_kwd": "entity" if name else "relation",
        "source_chunk_ids": chunks or ["c1"],
        "content_with_weight": json.dumps({"name": name, **payload}),
    }


def test_merge_entities_edges_and_provenance() -> None:
    result = merge_graph(
        [
            item("a", "Mars", aliases=["A"], chunks=["c1", "c1", "-1"]),
            item("b", "mars", aliases=["B", "A"], description="The red planet", chunks=["c1", "c2"]),
            item("b", "Sun"),
            item("b", "Mars", type="person"),
            item("b", "-1"),
            item("a", source="mars", target="Sun"),
            item("b", source="Mars", target="sun"),
            item("a", source="sun", target="mars", type="reverse"),
            item("b", source="Mars", target="Mars"),
            item("b", source="Mars", target="Phobos"),
            item("b", source="Mars", target="Sun", mode="set"),
        ]
    )
    assert len(result["entities"]) == 3
    planet = result["entities"][0]
    assert planet["mention_count"] == 2 and planet["description"] == "The red planet"
    assert planet["aliases"] == ["A", "B"] and planet["source_doc_ids"] == ["a", "b"]
    assert planet["sources"] == [{"document_id": "a", "chunk_ids": ["c1"]}, {"document_id": "b", "chunk_ids": ["c1", "c2"]}]
    edge, reverse = result["relations"]
    assert edge["from"] == "Mars" and edge["to"] == "Sun" and edge["source_doc_ids"] == ["a", "b"]
    assert (reverse["from"], reverse["to"], reverse["type"]) == ("Sun", "Mars", "reverse")


def test_only_one_owner_and_known_child_are_eligible() -> None:
    group = [{"id": "one", "kind": "graph"}, {"id": "two", "kind": "knowledge_graph"}, {"id": "three", "kind": "timeline"}, {"id": "bad", "kind": "graph"}, {"id": "wiki", "kind": "artifacts"}]
    docs = [{"doc_id": "same", "compilation_template_ids": [key], "parts": [key]} for key in ["one", "two", "three", "bad", "wiki", "absent"]]
    docs.extend([{"doc_id": "q", "compilation_template_ids": ["one", "two"]}, {"doc_id": "q", "compilation_template_ids": ["one"], "compilation_template_kind_kwd": "timeline"}])
    groups = [group, [{"id": "bad", "kind": "graph"}]]
    active = jobs._group_sources(docs, groups, "knowledge_graph")
    assert active == {("knowledge_graph", "one"): [docs[0]], ("knowledge_graph", "two"): [docs[1]]}
    assert len(jobs._group_sources(docs, groups, None)) == 3
    version = jobs.input_digest(active)
    docs[1]["parts"] = ["revision2"]
    assert version != jobs.input_digest(active)


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        ("graph", "knowledge_graph"),
        ("mindmap", "mind_map"),
        (" Mind-Map ", "mind_map"),
        ("session_graph", "session_graph"),
        ("timeline", "timeline"),
        ("session_essence", "session_essence"),
        ("structure", None),
        ("", None),
        ("wiki", None),
    ],
)
def test_kind(value: str, kind: str | None) -> None:
    assert jobs.structure_kind(value) == kind


def test_legacy_graph_spelling_is_read_only_and_canonical_description_wins() -> None:
    from api.db.services.structure_graph_service import read_graph

    row = {"content_with_weight": json.dumps({"entities": [{"name": "old", "discription": "before"}, {"name": "new", "discription": "before", "description": "after"}]})}
    assert read_graph(row)["entities"] == [{"name": "old", "description": "before"}, {"name": "new", "description": "after"}]
    assert "discription" in row["content_with_weight"]
