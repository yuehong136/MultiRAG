"""Exercise SDK request shapes and verify results through an independent Milvus client."""

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import numpy as np
import pytest
from pymilvus import DataType, MilvusClient
from sqlalchemy.orm import Session

from api.apps import datav_app
from api.db.services import qa_service as qa
from api.service.semantic_layer_service import text_embedding_service as semantic
from api.service.semantic_layer_service.models import OwnerType, SemanticElementType, SemanticTextData
from common.config_utils import CONFIGS
from core.utils.milvus_conn import MilvusConnection


@pytest.fixture
def sdk_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, MilvusClient, str]]:
    config = CONFIGS["milvus"]
    options = {"uri": config["hosts"], "user": config.get("username", ""), "password": config.get("password", ""), "token": config.get("token", ""), "db_name": config.get("db_name") or "default"}
    store = MilvusConnection()
    writer, reader = MilvusClient(**options), MilvusClient(**options)
    prefix = "sdk_path_" + uuid4().hex
    monkeypatch.setattr(store, "get_client", lambda: writer)
    try:
        yield store, reader, prefix
    finally:
        for name in (prefix, prefix + "_v2"):
            if reader.has_collection(name):
                reader.drop_collection(name)
            assert not reader.has_collection(name)
        reader.close()
        writer.close()


def test_datav_metric_paging_filter_and_table_aggregate(sdk_store: tuple[Any, MilvusClient, str]) -> None:
    store, reader, name = sdk_store
    schema = reader.create_schema()
    schema.add_field("row_number", DataType.INT64, is_primary=True)
    schema.add_field("vector", DataType.FLOAT_VECTOR, dim=2)
    schema.add_field("doc_id", DataType.VARCHAR, max_length=64)
    schema.add_field("docnm_kwd", DataType.VARCHAR, max_length=64)
    schema.add_field("chunk_data", DataType.JSON)
    indexes = store.prepare_index_params("vector", index_type="FLAT", metric_type="L2")
    store.create_collection(name, schema=schema, index_params=indexes, consistency_level="Strong")
    owner = "O'Brien 中文"
    for start in range(0, 17_000, 1000):
        rows = [{"row_number": i, "vector": [float(i), 0.0], "doc_id": owner if i < 10 else "other", "docnm_kwd": "doc", "chunk_data": {"n": 1}} for i in range(start, start + 1000)]
        assert store.upsert(name, rows)["upsert_count"] == len(rows)
    assert reader.query(name, output_fields=["count(*)"], consistency_level="Strong")[0]["count(*)"] == 17_000
    assert store.sql(f"SELECT COUNT(*) AS n FROM {name}", 1, "json") == {"rows": [[17_000]], "columns": [{"name": "n"}]}
    assert store.sql(f'SELECT SUM(chunk_data["n"]) AS n FROM {name}', 1, "json") == {"rows": [[17_000]], "columns": [{"name": "n"}]}
    bound: dict[str, Any] = {}
    expression = datav_app.FilterConverter.to_milvus(datav_app.FilterCondition(equals={"doc_id": owner}), bound)
    for offset in (0, 2):
        hits, total = datav_app.execute_vector_search(
            store,
            datav_app.SupportedVectorDBType.MILVUS,
            name,
            [0.0, 0.0],
            "vector",
            ["doc_id"],
            expression,
            datav_app.SearchConfig(distance_type=datav_app.DistanceType.L2, offset=offset, limit=2),
            filter_params=bound,
        )
        normalized = datav_app.ResultNormalizer.normalize_milvus(hits, ["doc_id"], datav_app.DistanceType.L2)
        assert total == 2
        assert [(hit.id, hit.distance, hit.fields["doc_id"]) for hit in normalized] == [(str(i), float(i * i), owner) for i in range(offset, offset + 2)]


def test_qa_templates_preserve_other_tenant_in_both_versions(sdk_store: tuple[Any, MilvusClient, str], monkeypatch: pytest.MonkeyPatch) -> None:
    store, reader, name = sdk_store
    monkeypatch.setitem(vars(qa.settings), "docStoreConn", store)
    monkeypatch.setattr(qa, "QA_TEMPLATE_COLLECTION", name)
    embedding = Mock()
    embedding.encode.return_value = (np.array([[1.0, 0.0]]), 1)
    embedding.encode_queries.return_value = ([1.0, 0.0], 1)
    monkeypatch.setattr(qa, "_get_embedding_bundle", lambda *_: embedding)
    svc, matcher = qa.QATemplateStorageService(), qa.QATemplateMatchingService()
    mine, other = "O'Brien", "second"
    template = {"qa_id": "qa-example", "question_canonical": "测试 question", "needed_params": [], "sql_template": "SELECT 1"}
    for tenant in [mine, other]:
        assert svc.store_templates_v2(Mock(spec=Session), [template], tenant)["success"]
        assert svc.store_templates(Mock(spec=Session), [template], tenant)["success"]
    assert svc.store_templates(Mock(spec=Session), [template], mine)["success"]
    for collection in (name, name + "_v2"):
        assert reader.query(collection, output_fields=["count(*)"], consistency_level="Strong")[0]["count(*)"] == 2
    quoted_key = f"{mine}_{template['qa_id']}_canonical"
    assert [r["id"] for r in store.query(name, ids=quoted_key, output_fields=["id"], consistency_level="Strong")] == [quoted_key]
    assert store.query(name, ids=[], limit=10) == []
    assert matcher.find_best_template(Mock(spec=Session), "question", mine, threshold=0.0)["qa_id"] == template["qa_id"]
    assert svc.delete_templates_by_qa_ids([template["qa_id"]], mine)["deleted_count"] == 1
    assert matcher._get_available_collection(mine) == (name, "v1")
    assert svc.clear_tenant_templates(mine)["success"]
    for collection in (name, name + "_v2"):
        assert [row["tenant_id"] for row in reader.query(collection, filter="", limit=10, output_fields=["tenant_id"], consistency_level="Strong")] == [other]
    assert matcher._get_available_collection(mine) == (None, None)


async def test_semantic_store_search_and_scoped_delete(sdk_store: tuple[Any, MilvusClient, str], monkeypatch: pytest.MonkeyPatch) -> None:
    store, reader, name = sdk_store
    monkeypatch.setitem(vars(semantic.settings), "docStoreConn", store)
    embedding = Mock()
    embedding.encode.side_effect = lambda texts: (np.array([[1.0, 0.0]] * len(texts)), 1)
    monkeypatch.setattr(semantic, "get_model_config_by_type_and_name", lambda *_: {})
    monkeypatch.setattr(semantic, "LLMBundle", lambda *_: embedding)
    service = semantic.TextEmbeddingService(Mock(spec=Session), SimpleNamespace(id="tenant"))
    service.COLLECTION_NAME = name
    element = SemanticElementType.TERM
    owner = "O'Brien"
    await service.save_semantic_texts_to_embedding_batch(
        [SemanticTextData("one", element.value, "a", "model", dataset_id=owner), SemanticTextData("two", element.value, "b", "model", dataset_id="other")]
    )
    assert embedding.encode.call_count == 1
    reader.flush(name)
    hits = await service.search_similar_vectors("one", "model", element_types=[element], dataset_ids=[owner])
    assert [hit["original_id"] for hit in hits] == ["a"]
    await service.delete_by_owner_type_and_id(OwnerType.DATASET, owner)
    assert [row["original_id"] for row in reader.query(name, filter="", limit=10, output_fields=["original_id"], consistency_level="Strong")] == ["b"]
    await service.delete_by_element_type_and_id(element, "b")
    assert reader.query(name, output_fields=["count(*)"], consistency_level="Strong")[0]["count(*)"] == 0
