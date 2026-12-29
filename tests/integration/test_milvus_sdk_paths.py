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

from api.service.semantic_layer_service import text_embedding_service as semantic
from api.service.semantic_layer_service.models import OwnerType, SemanticElementType, SemanticTextData
from common.config_utils import CONFIGS
from common.doc_store.doc_store_base import OrderByExpr
from common.doc_store.retrieval_sql import scoped_select, source_select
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


def test_table_aggregate_scans_all_rows(sdk_store: tuple[Any, MilvusClient, str]) -> None:
    store, reader, name = sdk_store
    schema = reader.create_schema()
    schema.add_field("row_number", DataType.INT64, is_primary=True)
    schema.add_field("vector", DataType.FLOAT_VECTOR, dim=2)
    schema.add_field("doc_id", DataType.VARCHAR, max_length=64)
    schema.add_field("kb_id", DataType.VARCHAR, max_length=64)
    schema.add_field("docnm_kwd", DataType.VARCHAR, max_length=64)
    schema.add_field("chunk_data", DataType.JSON)
    schema.add_field("note", DataType.VARCHAR, nullable=True, max_length=128)
    indexes = store.prepare_index_params("vector", index_type="FLAT", metric_type="L2")
    store.create_collection(name, schema=schema, index_params=indexes, consistency_level="Strong")
    owner = "O'Brien LIMIT 3 AND 中文"
    for start in range(0, 17_000, 1000):
        rows = [
            {
                "row_number": i,
                "kb_id": "visible" if i < 6 else "hidden",
                "vector": [float(i), 0.0],
                "doc_id": owner if i < 10 else "other",
                "docnm_kwd": "doc",
                "chunk_data": {"n": 1, "kb_id": "spreadsheet", "doc_id": "spoofed"},
                "note": "" if i == 0 else None,
            }
            for i in range(start, start + 1000)
        ]
        assert store.get_client().upsert(name, rows)["upsert_count"] == len(rows)
    assert reader.query(name, output_fields=["count(*)"], consistency_level="Strong")[0]["count(*)"] == 17_000
    assert store.sql(f"SELECT COUNT(*) AS n FROM {name}", 1, "json") == {"rows": [[17_000]], "columns": [{"name": "n"}]}
    assert store.sql(f'SELECT SUM(chunk_data["n"]) AS n FROM {name}', 1, "json") == {"rows": [[17_000]], "columns": [{"name": "n"}]}
    scoped = scoped_select(f"SELECT SUM(chunk_data[\"n\"]) AS n FROM {name} WHERE row_number >= 0 OR doc_id = 'other'", name, ["visible", "second"], [owner, "missing"], milvus=True)
    assert store.sql(scoped, 1, "json")["rows"] == [[6]]
    cited = source_select(scoped, name, "docnm_kwd", True, milvus=True)
    assert store.sql(cited, 20, "json")["rows"] == [[owner, "doc", "visible"]] * 6
    escaped_owner = owner.replace("'", "''")
    sql = f"SELECT COUNT(*) AS n FROM {name} WHERE doc_id = '{escaped_owner}' AND row_number >= 1 AND row_number <= 7 AND row_number <> 3 AND note IS NULL"
    assert store.sql(sql, 1, "json")["rows"] == [[6]]
    assert store.sql(f"SELECT COUNT(*) AS n FROM {name} WHERE note IS NOT NULL", 1, "json")["rows"] == [[1]]
    # Force application sorting and read a page beyond the SDK result window.
    rows, total = store.search(["row_number"], [], {}, [], OrderByExpr().asc("row_number"), 16_991, 3, name, [])
    assert total == 17_000 and [row["row_number"] for row in rows] == [16_991, 16_992, 16_993]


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
