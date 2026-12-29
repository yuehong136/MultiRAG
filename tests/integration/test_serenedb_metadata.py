"""Tenant- and KB-scoped metadata, inspected independently over SQL."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
import pytest

from core.utils.serenedb_conn import SereneDBConnection


def test_metadata_conflicts_and_paging() -> None:
    table = "multirag_doc_meta_" + uuid4().hex
    store = SereneDBConnection()
    try:
        with psycopg.connect(os.environ["SERENEDB_DSN"], autocommit=True) as inspect:
            rows = [{"id": f"item_{i}", "kb_id": "k", "meta_fields": {"old": i}} for i in range(1007)]
            assert store.insert(rows, table, "k") == []
            store.insert([{"id": "other", "kb_id": "neighbor", "meta_fields": {"old": True}}], table, "neighbor")
            assert len(dict(store.iter_doc_metadata(table, ["k"]))) == 1007
            with pytest.raises(ValueError):
                store.patch_meta_fields(table, "other", "k", {"evil": 1}, [])
            assert store.insert([{"id": "item_0", "kb_id": "k", "meta_fields": {"dot.name": "中文"}}], table, "k") == []
            assert inspect.execute(f"SELECT meta_fields FROM {table} WHERE id='item_0'").fetchone() == ({"dot.name": "中文"},)
            with ThreadPoolExecutor(max_workers=4) as pool:
                assert all(pool.map(lambda i: store.patch_meta_fields(table, "item_0", "k", {f"field{i}": i}, []), range(4)))
            fields = {f"field{i}": i for i in range(4)}
            assert inspect.execute(f"SELECT meta_fields FROM {table} WHERE id='item_0'").fetchone() == ({**fields, "dot.name": "中文"},)
            store.patch_meta_fields(table, "item_0", "k", {}, ["dot.name", *fields])
            assert inspect.execute(f"SELECT COUNT(*) FROM {table} WHERE id='item_0'").fetchone() == (0,)
            assert store.patch_meta_fields(table, "new", "k", {"nested": {"city": "武汉"}}, [])
            assert inspect.execute(f"SELECT meta_fields FROM {table} WHERE id='new'").fetchone() == ({"nested": {"city": "武汉"}},)
            assert store.delete({"id": "other"}, table, "k") == 0
            assert inspect.execute(f"SELECT meta_fields FROM {table} WHERE id='other'").fetchone() == ({"old": True},)
    finally:
        store.delete_idx(table, "")
        store.close()
