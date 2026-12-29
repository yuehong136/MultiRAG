"""Keyword focus and semantic fallback over real SQL and Milvus publication boundaries."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from api.db.services import structure_graph_service
from core.utils.compilation_index import CompilationIndex
from tests.support.dataset_search_http import request
from tests.support.dataset_search_http import search_api as search_api
from tests.support.dataset_structure import execute
from tests.support.dataset_structure import structures as structures
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api
from tests.support.structure_graph_search import graph_sources as graph_sources

Data = dict[str, Any]


def _fetch(env: Data, path: str, **params: str) -> Data:
    response = request(env, "GET", path, params=params)
    result = response.json()
    assert response.status_code == 200 and result["code"] == 0, result
    assert "no-store" in response.headers["Cache-Control"]
    return result["data"]


def test_compiled_graph_queries(graph_sources: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    env = graph_sources
    path = f"/documents/{env['doc']}/structure/graph"
    encode = Mock(return_value=([1.0] + [0.0] * 767, 0))
    bundle = AsyncMock(return_value=SimpleNamespace(encode_queries=encode))
    monkeypatch.setattr(structure_graph_service, "build_named_bundle_async", bundle)
    (all_nodes,) = _fetch(env, path)["templates"]
    assert len(all_nodes["entities"]) == 4 and len(all_nodes["relations"]) == 3
    for query in ("Mars", "red PLANET", "mar", "Martian soil"):
        (focused,) = _fetch(env, path, keywords=query)["templates"]
        assert focused["template_id"] == env["template"]
        assert {r["name"] for r in focused["entities"]} == {"Orbit", "Mars", "Phobos"}
        assert {(r["from"], r["to"]) for r in focused["relations"]} == {("Orbit", "Mars"), ("Mars", "Phobos")}
        assert {i for r in focused["entities"] for i in r["source_chunk_ids"]} == {"e-Orbit", "e-Mars", "e-Phobos"}
    bundle.assert_awaited_once_with(env["owners"][0], "embedding", "controlled")
    encode.assert_called_once_with("martian soil")
    bundle.side_effect = RuntimeError("embedding unavailable")
    assert _fetch(env, path, keywords="foreign")["templates"] == []
    assert request(env, "GET", path.replace(env["doc"], env["second_doc"])).json()["code"] != 0
    denied = {**env, "dataset": env["foreign"]}
    assert request(denied, "GET", path).json()["code"] != 0

    graph = "/artifacts/graph"

    def titles(**params: str) -> list[str]:
        data = _fetch(env, graph, **params)
        nodes = {(n["type"], n["slug"]) for n in data["entities"]}
        assert {(edge[side + "_type"], edge[side]) for edge in data["relations"] for side in ("from", "to")} == nodes
        assert all("content_with_weight" not in n for n in data["entities"])
        return [n["name"] for n in data["entities"]]

    assert set(titles()) == {"Atlas", "Earth", "Moon", "Rare"}
    for query in ("Rare", "Uncommon", "calendar"):
        assert titles(keywords=query) == ["Rare", "Earth"]
    assert titles(top_n="2") == ["Atlas", "Earth"]
    assert titles(top_n="0") == titles(top_n="-1") == []
    assert titles(top_n="9000") == titles()
    for params in ({"topN": "2"}, {"top_n": "bad"}, {"top_n": "1.5"}, {"top_n": "1", "topN": "1"}, [("top_n", "2"), ("top_n", "3")]):
        assert request(env, "GET", graph, params=params).status_code == 400
    assert titles(keywords="Rare", node="concept/earth") == ["Earth", "Moon"]
    assert titles(keywords="Rare", node="missing") == []
    for hidden in ("Alone", "unknown", "article body", "Private"):
        assert titles(keywords=hidden) == []
    assert request(denied, "GET", graph).json()["code"] != 0


def test_semantic_neighborhood_uses_only_published_dataset_entities(structures: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    env = structures
    execute(env, "structure_graph")
    endpoint = "/artifacts/structure"
    query = {"kind": "graph", "keywords": "galaxies"}
    bundle = AsyncMock(return_value=SimpleNamespace(encode_queries=Mock(return_value=([1.0] + [0.0] * 767, 0))))
    monkeypatch.setattr(structure_graph_service, "build_named_bundle_async", bundle)
    native_rank = CompilationIndex.rank
    seen = []

    def rank(index: CompilationIndex, manifests: list[Data], vector: list[float | int], limit: int, threshold: float) -> list[Data]:
        seen.append(manifests)
        return native_rank(index, manifests, vector, limit, threshold)

    monkeypatch.setattr(CompilationIndex, "rank", rank)
    for threshold in (1024, 2):
        monkeypatch.setattr(structure_graph_service, "GRAPH_FULL_THRESHOLD", threshold)
        (focused,) = _fetch(env, endpoint, **query)["templates"]
        assert focused["template_name"] == "Stars"
        assert {e["name"] for e in focused["entities"]} == {"Stars", "West", "East"}
        assert {(r["from"], r["to"]) for r in focused["relations"]} == {("West", "Stars"), ("East", "Stars")}
        assert {s["document_id"] for item in focused["entities"] for s in item["sources"]} == set(env["documents"])
        assert len(seen[-1]) == 6
        assert all(m["scope_kwd"] == "dataset" and m["doc_id"] == env["dataset"] and m["knowledge_graph_kwd"] == "entity" for m in seen[-1])
    assert len(seen) == 2
    monkeypatch.setattr(CompilationIndex, "rank", lambda *_: [{"id": env["source"][0]["id"]}])
    assert request(env, "GET", endpoint, params=query).status_code == 503
    assert request({**env, "dataset": env["foreign"]}, "GET", endpoint, params=query).status_code == 404
    bundle.side_effect = RuntimeError("embedding unavailable")
    assert not _fetch(env, endpoint, **query)["templates"]
    assert len(_fetch(env, endpoint, kind="graph", keywords="sTaRs")["templates"]) == 1
