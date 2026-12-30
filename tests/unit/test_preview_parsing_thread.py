"""Previews parse in a worker thread: a parser may open an event loop of its own."""

import asyncio
import json
import threading
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from api.db.services import document_service
from api.db.services.document_service import DocumentService
from api.db.services.pipeline_analysis_service import PipelineAnalysisService


@pytest.fixture(autouse=True)
def parsed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Parse the way a video does, which fails on a thread that already runs a loop."""
    calls: list[str] = []

    async def describe(kind: str) -> list[dict[str, Any]]:
        calls.append(kind)
        return [{"content_with_weight": "described"}]

    for kind in ("preview_file_chunks", "preview_document_chunks"):
        monkeypatch.setattr(DocumentService, kind, lambda *_args, _kind=kind, **_kwargs: asyncio.run(describe(_kind)))
    monkeypatch.setattr(DocumentService, "accessible", lambda *_args: True)
    monkeypatch.setattr(document_service.REDIS_CONN, "set_obj", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(document_service.REDIS_CONN, "delete", lambda *_args: True)
    return calls


@pytest.mark.parametrize("batch", [{}, {"batch_size": 10}])
def test_uploaded_file_preview(client: TestClient, parsed: list[str], batch: dict[str, int]) -> None:
    response = client.post("/v1/document/preview_chunks", data={"request": json.dumps(batch)}, files={"file": ("clip.mp4", b"video")})
    assert response.status_code == 200 and response.json()["retcode"] == 0, response.text
    assert response.json()["data"]["count"] == 1 and parsed == ["preview_file_chunks"]


def test_stored_document_preview(client: TestClient, parsed: list[str]) -> None:
    response = client.post("/v1/document/preview_chunks", json={"doc_id": "document"})
    assert response.status_code == 200 and response.json()["retcode"] == 0, response.text
    assert response.json()["data"]["count"] == 1 and parsed == ["preview_document_chunks"]


async def test_pipeline_analysis_reparses_a_document(db: Session, parsed: list[str]) -> None:
    service = object.__new__(PipelineAnalysisService)
    service.db = db
    assert await service._parse_document("document") == [{"content_with_weight": "described"}]
    assert parsed == ["preview_document_chunks"]


async def test_cancelled_preview_keeps_its_session_until_parsing_ends(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    entered, release = threading.Event(), threading.Event()

    def parse(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        entered.set()
        assert release.wait(10)
        return []

    monkeypatch.setattr(DocumentService, "preview_document_chunks", parse)
    service = object.__new__(PipelineAnalysisService)
    service.db = db
    task = asyncio.create_task(service._parse_document("document"))
    assert await asyncio.to_thread(entered.wait, 10)
    task.cancel()
    # The caller closes the session as soon as this returns.
    assert not (await asyncio.wait({task}, timeout=0.1))[0]
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
