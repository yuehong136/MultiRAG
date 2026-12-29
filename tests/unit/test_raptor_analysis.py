"""Exercise the actual form boundaries and RAPTOR paths with controlled model calls."""

import json
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.orm import Session

from api.apps import document_app as routes
from api.db import db_models
from api.db.services import document_analysis_service as direct
from api.db.services import pipeline_analysis_service as pipeline
from common.raptor_config import RaptorSettings
from core.advanced_rag.knowlege_compile.raptor import RecursiveAbstractiveProcessing4TreeOrganizedRetrieval as Raptor
from core.svr import task_executor as worker

OPTIONS = {"max_token": 1024, "clustering_threshold": 0, "clustering_ratio": 1, "prompt": "Condense {cluster_content}"}


def app_with_identity(db: Session) -> FastAPI:
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_db] = lambda: db
    app.dependency_overrides[routes.manager] = lambda: SimpleNamespace(id="owner")
    return app


async def test_form_rejections_are_atomic(monkeypatch: pytest.MonkeyPatch) -> None:
    queue = AsyncMock()
    monkeypatch.setattr(routes, "queue_analyze_v2_task", queue)
    monkeypatch.setattr(routes, "PipelineAnalysisService", lambda *_: pytest.fail("invalid request reached pipeline"))
    monkeypatch.setattr(routes, "DocumentAnalysisService", lambda *_: pytest.fail("invalid request reached analysis"))
    with Session() as db:
        async with AsyncClient(transport=ASGITransport(app=app_with_identity(db)), base_url="http://fixture") as http:
            for invalid in (
                {"max_cluster": 8},
                {"threshold": 0.2},
                {"random_seed": 1},
                {"tree_order": 4},
                {"clustering_ratio": "1"},
                {"clustering_threshold": True},
                {"max_token": 511},
                {"max_token": 2049},
                {"clustering_ratio": -1},
                {"clustering_threshold": 2},
                {"prompt": None},
            ):
                for endpoint in ("/analyze_v2", "/run_analyze_v2", "/analyze"):
                    body = {"raptor_config": json.dumps(invalid)} if endpoint == "/analyze" else {"request": json.dumps({"raptor_config": invalid})}
                    res = await http.post(endpoint, files={"file": ("notes.txt", b"content", "text/plain")}, data=body)
                    assert res.status_code == 400, (endpoint, res.text)
    queue.assert_not_awaited()


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> list[tuple[RaptorSettings, list[str]]]:
    calls = []

    async def summarize(self: Raptor, texts: list[str], *_args: Any) -> tuple[str, np.ndarray]:
        calls.append((self._settings, texts))
        return "Heading\nSummary", np.ones(2)

    monkeypatch.setattr(Raptor, "_summarize_texts", summarize)
    monkeypatch.setattr(Raptor, "_check_task_canceled", lambda *_: None)
    return calls


async def test_sync_form_reaches_real_summary_and_queued_form_carries_identical_settings(monkeypatch: pytest.MonkeyPatch, captured: list[tuple[RaptorSettings, list[str]]]) -> None:
    queue = AsyncMock(return_value="job")
    monkeypatch.setattr(routes, "queue_analyze_v2_task", queue)
    monkeypatch.setattr(pipeline, "TermWeightDealer", Mock())
    monkeypatch.setattr(pipeline, "get_tenant_default_model_by_type", lambda *_: {})
    monkeypatch.setattr(pipeline, "LLMBundle", Mock())
    chunks = [{"content_with_weight": str(i), "embeddings": np.ones(2)} for i in range(3)]
    read = AsyncMock(return_value=chunks)
    extract = AsyncMock(return_value={"notes": "fixture"})
    monkeypatch.setattr(pipeline.PipelineAnalysisService, "_get_document_chunks", read)
    monkeypatch.setattr(pipeline.PipelineAnalysisService, "_extract_metadata", extract)
    body = {"doc_id": "source", "kb_id": "kb", "processing_strategy": "raptor", "raptor_config": OPTIONS, "parser_config": {"pdf": {"lang": "English"}}}
    with Session() as db:
        async with AsyncClient(transport=ASGITransport(app=app_with_identity(db)), base_url="http://fixture") as http:
            for endpoint in ("/analyze_v2", "/run_analyze_v2"):
                response = await http.post(endpoint, data={"request": json.dumps(body)})
                assert response.status_code == 200, response.text
    assert len(captured) == 1
    assert captured[0][0].clustering_threshold == 0 and captured[0][0].clustering_ratio == 1
    assert captured[0][1] == ["0", "1", "2"]
    assert read.await_args.kwargs["parser_config"] == body["parser_config"]
    assert extract.await_args.kwargs["processed_data"] == {"summaries": ["Heading\nSummary"], "cluster_count": 1}
    assert queue.await_args.kwargs["config"]["raptor_config"] == OPTIONS


async def test_direct_form_forwards_validated_settings_to_long_document(monkeypatch: pytest.MonkeyPatch, captured: list[tuple[RaptorSettings, list[str]]]) -> None:
    chunks = [{"content_with_weight": str(i)} for i in range(11)]
    monkeypatch.setattr(direct.DocumentAnalysisService, "_get_document_chunks", AsyncMock(return_value=chunks))
    monkeypatch.setattr(direct.DocumentAnalysisService, "_get_embedding_model", lambda *_: SimpleNamespace(llm_name="embedding"))
    monkeypatch.setattr(direct.DocumentAnalysisService, "_get_llm_model", Mock())
    monkeypatch.setattr(direct, "get_embed_cache", lambda *_: np.ones(2))
    monkeypatch.setattr(direct, "db_connection", lambda: nullcontext())
    monkeypatch.setattr(direct, "get_tenant_default_model_by_type", lambda *_: {})
    monkeypatch.setattr(direct, "LLMBundle", Mock())
    with Session() as db:
        async with AsyncClient(transport=ASGITransport(app=app_with_identity(db)), base_url="http://fixture") as http:
            response = await http.post(
                "/analyze", files={"file": ("notes.txt", b"content", "text/plain")}, data={"include_summary": "false", "include_tags": "false", "raptor_config": json.dumps(OPTIONS)}
            )
            assert response.status_code == 200, response.text
            assert response.json()["data"]["metadata"]["raptor_config"] == OPTIONS
    assert len(captured) == 1 and captured[0][0].max_token == 1024 and len(captured[0][1]) == 11


@pytest.mark.parametrize("strategy", ["raptor", "hybrid"])
async def test_queued_document_and_chapter_paths_revalidate_before_work(monkeypatch: pytest.MonkeyPatch, captured: list[tuple[RaptorSettings, list[str]]], strategy: str) -> None:
    rows = [{"content_with_weight": str(i), "q_2_vec": [1.0, 0.0]} for i in range(12)]
    chunks = Mock(return_value=rows)
    monkeypatch.setitem(vars(worker.settings), "retriever", SimpleNamespace(chunk_list=chunks))
    monkeypatch.setattr(worker, "rebind_model_config", lambda *_: {})
    model = SimpleNamespace(tenant_id="owner", encode=lambda _: ([np.array([1.0, 0.0])], 1))
    monkeypatch.setattr(worker, "LLMBundle", lambda *_: model)
    monkeypatch.setattr(worker, "_get_default_metadata_fields", lambda: [])
    monkeypatch.setattr(worker, "_hierarchical_merge", AsyncMock(return_value={"chapters": [{"title": "section", "chunks": rows}]}))
    saved = SimpleNamespace(chunk_ids="")
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = saved
    monkeypatch.setattr(db_models, "db_connection", lambda: nullcontext(db))

    async def run(settings: dict[str, Any]) -> dict[str, Any]:
        config = {"doc_id": "source", "kb_id": "kb", "processing_strategy": strategy, "raptor_config": settings}
        task = {"tenant_id": "owner", "id": "job", "chunk_ids": json.dumps({"config": config})}
        return await worker.run_analyze_v2_task(task, model, model, 2, db)

    with pytest.raises(ValueError, match="random_seed"):
        await run({"random_seed": 1})
    chunks.assert_not_called()
    result = await run(OPTIONS)
    assert result["processing_info"]["cluster_count"] == 1 and len(captured) == 1
    assert captured[0][0].clustering_threshold == 0 and captured[0][0].clustering_ratio == 1
    assert captured[0][1] == [str(i) for i in range(12)]
    assert json.loads(saved.chunk_ids)["result"] == result
