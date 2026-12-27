"""Only the dataset-scoped REST route may delete a document selection."""

import pytest
from fastapi.testclient import TestClient

from api.db.services.document_service import DocumentService
from api.db.services.file_service import FileService


def test_unscoped_delete_is_not_registered(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(DocumentService, "accessible", classmethod(lambda *args: True))
    monkeypatch.setattr(FileService, "delete_docs", classmethod(lambda cls, db, ids, user_id: calls.append(ids)))
    path = "/v1/document/rm"
    response = client.post(path, json={"doc_id": ["s3:bucket/file.txt", "s3:bucket/file.txt"]})
    assert response.status_code == 404
    assert calls == []
    assert path not in client.app.openapi()["paths"]
