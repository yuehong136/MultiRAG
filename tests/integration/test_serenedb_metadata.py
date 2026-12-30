"""Tenant- and KB-scoped metadata, inspected independently over SQL."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy.orm import Session

from api.db.services.doc_metadata_service import DocMetadataService
from common import resources, settings
from core.utils.serenedb_conn import SereneDBConnection
from tests.support.dataset_management_http import management_api as management_api
from tests.support.dataset_management_http import request_api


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


def test_production_metadata_service_scoped_to_authorized_kbs(management_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = management_api
    tenant = env["users"][0]
    kb, other, _ = env["datasets"]
    doc, other_doc, _ = env["documents"]
    monkeypatch.setenv("DOC_ENGINE", "serenedb")
    store = resources._create_doc_store("serenedb")
    monkeypatch.setitem(vars(settings), "docStoreConn", store)
    table = "multirag_doc_meta_" + tenant
    try:
        with Session(env["engine"]) as db, psycopg.connect(os.environ["SERENEDB_TEST_DSN"], autocommit=True) as independent:
            assert DocMetadataService.insert_document_metadata(db, doc, {"status": "old", "unused": "stale"})
            assert DocMetadataService.update_document_metadata(db, doc, {"status": "review"})
            assert DocMetadataService.insert_document_metadata(db, other_doc, {"status": "review"})
            assert independent.execute(f"SELECT meta_fields FROM {table} WHERE id=%s", (doc,)).fetchone() == ({"status": "review"},)
            assert DocMetadataService.get_document_metadata(db, doc) == {"status": "review"}
            assert DocMetadataService.get_metadata_for_documents(db, [doc, other_doc], kb) == {doc: {"status": "review"}}
            match = {"key": "status", "op": "in", "value": ["review"]}
            assert DocMetadataService.filter_doc_ids_by_meta_pushdown(db, [kb], [match]) == [doc]
            assert set(DocMetadataService.filter_doc_ids_by_meta_pushdown(db, [kb, other], [match]) or []) == {doc, other_doc}
            endpoint = f"/datasets/{kb}/documents/metadatas"
            payload = {"selector": {"document_ids": [doc]}, "updates": [{"key": "author", "value": "张三"}]}
            denied = request_api(env, "PATCH", endpoint, credential=env["keys"][1], payload=payload)
            assert denied.status_code == 200 and denied.json()["code"] == 102
            assert independent.execute(f"SELECT meta_fields FROM {table} WHERE id=%s", (doc,)).fetchone() == ({"status": "review"},)
            cross = request_api(env, "PATCH", endpoint, credential=env["keys"][0], payload={**payload, "selector": {"document_ids": [doc, other_doc]}})
            assert cross.status_code == 200 and cross.json()["code"] == 102
            response = request_api(env, "PATCH", endpoint, credential=env["keys"][0], payload=payload)
            assert response.status_code == 200 and response.json() == {"code": 0, "data": {"updated": 1, "matched_docs": 1}}, response.text
            assert dict(independent.execute(f"SELECT id,meta_fields FROM {table}").fetchall()) == {doc: {"status": "review", "author": "张三"}, other_doc: {"status": "review"}}
            response = request_api(env, "PATCH", endpoint, credential=env["keys"][0], payload={"selector": {"document_ids": [doc]}, "deletes": [{"key": "author"}]})
            assert response.status_code == 200 and response.json()["code"] == 0
            assert independent.execute(f"SELECT meta_fields FROM {table} WHERE id=%s", (doc,)).fetchone() == ({"status": "review"},)
            assert DocMetadataService.delete_document_metadata(db, doc, kb, tenant)
            assert independent.execute(f"SELECT id FROM {table}").fetchall() == [(other_doc,)]
    finally:
        store.delete_idx(table, "")
        store.close()
