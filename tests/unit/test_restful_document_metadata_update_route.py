from __future__ import annotations

from typing import Any

import pytest

from api.apps.services import document_api_service
from api.db.services.doc_metadata_service import DocMetadataService
from api.db.services.knowledgebase_service import KnowledgebaseService


@pytest.mark.parametrize(("method", "path"), [("PATCH", "documents/metadatas"), ("POST", "metadata/update")])
def test_restful_metadata_update_uses_canonical_static_route(client, monkeypatch, method, path):
    calls: list[tuple[Any, ...]] = []

    def _update(db, dataset_id, tenant_id, selector, updates, deletes):
        calls.append((db, dataset_id, tenant_id, selector, updates, deletes))
        return {"updated": 1, "matched_docs": 1}

    monkeypatch.setattr(document_api_service, "batch_update_document_metadata", _update)

    response = client.request(
        method,
        f"/api/v1/datasets/kb-1/{path}",
        json={"selector": {"document_ids": ["doc-1"]}, "updates": [{"key": "author", "value": "Ada"}]},
    )

    assert response.status_code == 200
    assert response.json()["data"] == {"updated": 1, "matched_docs": 1}
    assert calls[0][1:] == (
        "kb-1",
        "tenant-unit",
        {"document_ids": ["doc-1"]},
        [{"key": "author", "value": "Ada"}],
        [],
    )


def test_batch_update_filters_all_dataset_documents_when_ids_are_omitted(db, monkeypatch):
    monkeypatch.setattr(KnowledgebaseService, "accessible", classmethod(lambda cls, db, kb_id, user_id: True))
    monkeypatch.setattr(
        KnowledgebaseService,
        "list_documents_by_ids",
        classmethod(lambda cls, db, kb_ids: ["doc-1", "doc-2"]),
    )
    monkeypatch.setattr(
        DocMetadataService,
        "get_flatted_meta_by_kbs",
        classmethod(lambda cls, db, kb_ids: {"status": {"ready": ["doc-2"]}}),
    )
    monkeypatch.setattr(document_api_service, "convert_conditions", lambda condition: condition)
    monkeypatch.setattr(document_api_service, "meta_filter", lambda metadata, condition, logic: ["doc-2"])
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        DocMetadataService,
        "batch_update_metadata",
        classmethod(lambda cls, db, kb_id, doc_ids, updates, deletes: calls.append((db, kb_id, doc_ids, updates, deletes)) or 1),
    )

    result = document_api_service.batch_update_document_metadata(
        db,
        "kb-1",
        "user-1",
        {"metadata_condition": {"conditions": [{"name": "status", "value": "ready"}]}},
        [{"key": "owner", "value": "Ada"}],
        [],
    )

    assert result == {"updated": 1, "matched_docs": 1}
    assert calls == [(db, "kb-1", ["doc-2"], [{"key": "owner", "value": "Ada"}], [])]


def test_batch_update_rejects_documents_from_another_dataset(db, monkeypatch):
    monkeypatch.setattr(KnowledgebaseService, "accessible", classmethod(lambda cls, db, kb_id, user_id: True))
    monkeypatch.setattr(KnowledgebaseService, "list_documents_by_ids", classmethod(lambda cls, db, kb_ids: ["doc-1"]))

    with pytest.raises(document_api_service.MetadataBatchUpdateError, match="doc-other"):
        document_api_service.batch_update_document_metadata(
            db,
            "kb-1",
            "user-1",
            {"document_ids": ["doc-1", "doc-other"]},
            [{"key": "owner", "value": "Ada"}],
            [],
        )


def test_metadata_update_routes_replace_removed_legacy_routes(client):
    schema = client.app.openapi()

    assert schema["paths"]["/api/v1/datasets/{dataset_id}/documents/metadatas"]["patch"].get("deprecated") is not True
    assert "post" in schema["paths"]["/api/v1/datasets/{dataset_id}/metadata/update"]
    assert "/v1/document/metadata/update" not in schema["paths"]
    assert "put" not in schema["paths"]["/api/v1/datasets/{dataset_id}/documents/{document_id}"]


def test_batch_typed_updates_summary_and_delete_on_insert(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    records: dict[str, Any] = {"a": {"tags": ["old", "keep"], "malformed": [[], [7, None]]}}

    def save(_db: Any, identifier: str, tenant: str, kb: str, data: dict[str, Any]) -> bool:
        assert (tenant, kb) == ("owner", "dataset")
        records[identifier] = data
        return True

    store = SimpleNamespace(list_by_doc_ids=lambda _db, ids: {key: records[key] for key in ids if key in records}, upsert=save)
    monkeypatch.setattr(DocMetadataService, "_store", staticmethod(lambda: store))
    monkeypatch.setattr(DocMetadataService, "_kb_tenant", staticmethod(lambda *_: "owner"))
    updates = [
        {"key": "score", "valueType": "number", "value": [["42"]]},
        {"key": "tags", "match": "old", "valueType": "list", "value": [["new", "new"], "keep"]},
        {"key": "transient", "value": "remove"},
    ]
    assert DocMetadataService.batch_update_metadata(db, "dataset", ["a", "b"], updates, [{"key": "transient"}]) == 2
    assert records["a"]["tags"] == ["new", "keep"]
    assert "transient" not in records["a"]
    assert records["b"] == {"score": 42}
    summary = DocMetadataService.get_metadata_summary(db, "dataset", ["a", "b"])
    assert summary["score"] == {"type": "number", "values": [("42", 2)]}
    assert summary["malformed"]["values"] == [("7", 1)]


@pytest.mark.parametrize("update", [{"key": "a", "valueType": [], "value": 1}, {"key": "a", "value": None}, {"key": " ", "value": "ignored"}])
def test_batch_refuses_malformed_updates_before_reading_index(db: Any, monkeypatch: pytest.MonkeyPatch, update: dict[str, Any]) -> None:
    monkeypatch.setattr(KnowledgebaseService, "accessible", classmethod(lambda cls, db, kb_id, user_id: True))
    with pytest.raises(document_api_service.MetadataBatchUpdateError):
        document_api_service.batch_update_document_metadata(db, "kb", "owner", {}, [update], [])
