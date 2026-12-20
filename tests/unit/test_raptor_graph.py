"""RAPTOR graph parity for nested or top-level summary provenance."""

import xxhash

from api.db.services.raptor_graph_service import build_raptor_graph


def test_graph_links_only_adjacent_layers_and_deduplicates_content() -> None:
    text = "   文档  " + " ".join(str(i) for i in range(20))
    graph = build_raptor_graph(
        [
            {"content_with_weight": text, "raptor_layer_int": "1", "extra": '{"source_chunk_ids": ["c1", "c2"]}'},
            {"content_with_weight": "second", "raptor_layer_int": 1, "extra": {"source_chunk_ids": ["c3"]}},
            {"content_with_weight": "parent", "raptor_layer_int": 2, "source_chunk_ids": ["direct"], "extra": {"source_chunk_ids": ["fallback"]}},
            {"content_with_weight": "other parent", "raptor_layer_int": 2, "source_chunk_ids": "malformed"},
            {"content_with_weight": text, "raptor_layer_int": 3},
            {"content_with_weight": "isolated", "raptor_layer_int": 4},
        ]
    )
    first, second, parent, other, isolated = graph["entities"]
    assert first == {
        "id": xxhash.xxh128(text.encode()).hexdigest(),
        "name": "文档 " + " ".join(str(i) for i in range(15)),
        "description": text,
        "source_chunk_ids": ["c1", "c2"],
    }
    assert second["source_chunk_ids"] == ["c3"]
    assert parent["source_chunk_ids"] == ["direct"]
    assert other["source_chunk_ids"] == isolated["source_chunk_ids"] == []
    assert graph["relations"] == [{"from": p["id"], "to": c["id"]} for p in (parent, other) for c in (first, second)]


def test_malformed_layers_and_leaves_never_form_summary_nodes() -> None:
    rows = [{"content_with_weight": "source", "raptor_layer_int": layer} for layer in (None, "", "bad", [], -2, 0, float("inf"))]
    rows += [{"content_with_weight": content, "raptor_layer_int": 1} for content in (None, "  ", 123)]
    assert build_raptor_graph(rows) == {"entities": [], "relations": []}


def test_infinity_graph_reads_native_content_and_json_extra() -> None:
    graph = build_raptor_graph([{"content": "中文摘要", "raptor_layer_int": 1, "extra": '{"source_chunk_ids":["leaf"]}'}])
    (node,) = graph["entities"]
    assert node["description"] == "中文摘要"
    assert node["source_chunk_ids"] == ["leaf"]
