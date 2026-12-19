"""Real Milvus path readback and KGSearch consumption; not OceanBase DDL proof."""

import json
from typing import Any
from uuid import uuid4

import networkx as nx
import numpy as np
import redis

from common import settings
from common.config_utils import CONFIGS
from core.graphrag import utils
from core.graphrag.search import KGSearch
from tests.support.dataset_management_http import management_api as management_api
from tests.support.graphrag_acceptance import Embedding, native_rows
from tests.support.graphrag_acceptance import graphrag_api as graphrag_api
from tests.support.resource_journal import ResourceJournal


class QueryEmbedding(Embedding):
    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        assert text == "ALICE"
        return np.array([0.25, 0.75]), 0


async def test_entity_rank_and_paths_reach_real_keyword_retrieval(graphrag_api: dict[str, Any]) -> None:
    env = graphrag_api
    graph = nx.Graph()
    graph.graph["source_id"] = [env["documents"][0]]
    for name in ["ALICE", "BOB", "CAROL"]:
        graph.add_node(name, entity_type="person", description=name, source_id=graph.graph["source_id"])
    graph.add_edge("ALICE", "BOB", weight=3, description="knows", keywords=["knows"], source_id=graph.graph["source_id"])
    graph.add_edge("BOB", "CAROL", weight=7, description="knows", keywords=["knows"], source_id=graph.graph["source_id"])
    nx.set_node_attributes(graph, nx.pagerank(graph), "pagerank")
    change = utils.GraphChange(added_updated_nodes=set(graph.nodes), added_updated_edges=set(graph.edges))
    await utils.set_graph(env["tenant"], env["kb"], QueryEmbedding(), graph, change, None)
    # A separate native client reads committed rows, outside producer output.
    persisted = {row["entity_kwd"]: row for row in native_rows(env) if row.get("knowledge_graph_kwd") == "entity"}
    expected = [{"path": ["ALICE", "BOB", "CAROL"], "weights": [3.0, 7.0]}]
    assert json.loads(persisted["ALICE"]["n_hop_with_weight"]) == expected
    # rank_flt is a Milvus FLOAT; compare its exact float32 representation.
    assert np.float32(persisted["ALICE"]["rank_flt"]) == np.float32(graph.nodes["ALICE"]["pagerank"]) > 0
    result = await KGSearch(settings.docStoreConn).get_relevant_ents_by_keywords(["ALICE"], {}, [env["collection"]], [env["kb"]], QueryEmbedding())
    assert result["ALICE"]["n_hop_ents"] == expected
    assert result["ALICE"]["pagerank"] == persisted["ALICE"]["rank_flt"]
    assert result["ALICE"]["sim"] > 0.99
    env["record"]["entity_path_consumer"] = {"backend": "milvus", "persisted": persisted, "consumer": result}


async def test_embed_cache_mget_preserves_order_and_reuses_mixed_hits() -> None:
    class Model(Embedding):
        llm_name = "graphrag-cache-" + uuid4().hex

        def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
            calls.append(texts)
            return super().encode(texts)

    calls: list[list[str]] = []
    model = Model()
    items = [("ALICE", "ALICE"), ("BOB", "BOB"), ("ALICE->BOB", "ALICE->BOB: knows")]
    keys = [utils._embed_cache_key(model.llm_name, key) for key, _ in items]
    journal = ResourceJournal("graph-embedding-cache")
    cfg = CONFIGS["redis"]
    host, port = cfg["host"].rsplit(":", 1)
    with redis.Redis(host=host, port=int(port), password=cfg.get("password"), db=cfg.get("db", 1)) as reader:
        assert not reader.exists(*keys)
        for key in keys:
            journal.event("reserve-redis-key", key=key)
        try:
            utils.set_embed_cache(model.llm_name, "BOB", [0.75, 0.25])
            first = await utils._batch_embeddings(model, items)
            assert [row["q_2_vec"] for row in first] == [[0.25, 0.75], [0.75, 0.25], [0.25, 0.75]]
            assert reader.exists(*keys) == len(keys)
            assert all(0 < reader.ttl(key) <= 86400 for key in keys)
            assert await utils._batch_embeddings(model, items) == first
            assert calls == [["ALICE", "ALICE->BOB: knows"]]
        finally:
            reader.delete(*keys)
            assert not reader.exists(*keys)
            journal.event("redis-cleanup-readback", keys=keys, absent=True)
