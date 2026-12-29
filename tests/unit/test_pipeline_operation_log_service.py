"""Pipeline operation log regression tests."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy.orm import Session

from api.db.db_models import PipelineOperationLog
from api.db.services.document_service import DocumentService
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.db.services.pipeline_operation_log_service import PipelineOperationLogService
from api.db.services.task_service import GRAPH_RAPTOR_FAKE_DOC_ID, TaskService
from common.constants import PipelineTaskType, TaskStatus


def _document(*, progress: float = 1) -> SimpleNamespace:
    return SimpleNamespace(
        kb_id="kb-1",
        parser_id="naive",
        thumbnail="avatar",
        name="source.pdf",
        run=TaskStatus.DONE,
        progress=progress,
        progress_msg="document progress",
        process_begin_at=datetime(2026, 7, 17, 9, 0),
        process_duration=3.5,
        suffix="pdf",
        type="pdf",
        source_type="local/file",
        to_dict=lambda: {"id": "doc-1"},
    )


def _stub_log_storage(monkeypatch: pytest.MonkeyPatch) -> tuple[Session, list[dict]]:
    db = Session()
    query = MagicMock()
    query.return_value.filter.return_value.scalar.return_value = 0
    monkeypatch.setattr(db, "query", query)
    monkeypatch.setattr(db, "refresh", lambda *args, **kwargs: None)
    saved: list[dict] = []

    def fake_save(_db: Session, **kwargs) -> PipelineOperationLog:
        saved.append(kwargs)
        return PipelineOperationLog(**kwargs)

    monkeypatch.setattr(PipelineOperationLogService, "save", fake_save)
    monkeypatch.setattr(KnowledgebaseService, "get_by_id", lambda _db, _kb_id: SimpleNamespace(tenant_id="tenant-1"))
    return db, saved


def test_special_task_log_uses_task_progress_and_timing(monkeypatch: pytest.MonkeyPatch) -> None:
    db, saved = _stub_log_storage(monkeypatch)
    document = _document(progress=0.25)
    task_begin_at = datetime(2026, 7, 17, 10, 30)
    task = SimpleNamespace(
        id="task-1",
        doc_id=GRAPH_RAPTOR_FAKE_DOC_ID,
        task_type="graphrag",
        progress=1,
        progress_msg="GraphRAG done",
        begin_at=task_begin_at,
        process_duration=42.0,
    )
    document_updates: list[list[dict]] = []
    kb = SimpleNamespace(tenant_id="tenant-1", graphrag_task_id="task-1")

    monkeypatch.setattr(DocumentService, "get_by_id", lambda _db, document_id: document if document_id == "doc-1" else None)
    monkeypatch.setattr(DocumentService, "update_progress_immediately", lambda _db, documents, *, strict: document_updates.append(documents))
    monkeypatch.setattr(TaskService, "get_by_id", lambda _db, task_id: task if task_id == "task-1" else None)
    monkeypatch.setattr(KnowledgebaseService, "get_by_id", lambda _db, kb_id: kb if kb_id == "kb-1" else None)
    monkeypatch.setattr(KnowledgebaseService, "update_by_id", lambda *_: pytest.fail("must not commit the timestamp before the log"))

    PipelineOperationLogService.create(
        db,
        document_id=GRAPH_RAPTOR_FAKE_DOC_ID,
        pipeline_id="",
        task_type=PipelineTaskType.GRAPH_RAG,
        task_id="task-1",
        referred_document_id="doc-1",
    )

    assert document_updates == []
    assert len(saved) == 1
    assert saved[0]["document_id"] == GRAPH_RAPTOR_FAKE_DOC_ID
    assert saved[0]["pipeline_title"] == PipelineTaskType.GRAPH_RAG
    assert saved[0]["document_name"] == PipelineTaskType.GRAPH_RAG
    assert saved[0]["operation_status"] == TaskStatus.DONE
    assert saved[0]["progress"] == 1
    assert saved[0]["progress_msg"] == "GraphRAG done"
    assert saved[0]["process_begin_at"] == task_begin_at
    assert saved[0]["process_duration"] == 42.0
    assert kb.graphrag_task_finish_at == datetime(2026, 7, 17, 10, 30, 42)


def test_regular_task_log_is_created_after_progress_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    db, saved = _stub_log_storage(monkeypatch)
    document = _document(progress=0.5)
    document_updates: list[list[dict]] = []

    monkeypatch.setattr(DocumentService, "get_by_id", lambda _db, _document_id: document)
    monkeypatch.setattr(DocumentService, "update_progress_immediately", lambda _db, documents, *, strict: document_updates.append(documents))

    PipelineOperationLogService.create(
        db,
        document_id="doc-1",
        pipeline_id="",
        task_type=PipelineTaskType.PARSE,
    )

    assert document_updates == [[{"id": "doc-1"}]]
    assert len(saved) == 1
    assert saved[0]["progress"] == 0.5
    assert saved[0]["document_name"] == "source.pdf"


@pytest.mark.parametrize("raw", [None, "", "null", "[]", "{broken", [], 0, {}])
def test_absent_or_unreadable_log_returns_empty_definition(raw: object) -> None:
    assert PipelineOperationLogService.definition(raw) == {}


def test_preserve_static_fields_even_when_names_match_runtime_slots() -> None:
    import json

    fields = {"file": "original", "chunks": "section", "state": "condition", "inputs": "choices"}
    params = {"setups": fields, "outputs": {"json": {"value": "PRIVATE"}}, "inputs": {"file": "PRIVATE"}}
    raw = {"components": {"Parser": {"obj": {"params": params}}}, "variables": fields, "state": {"Parser": "PRIVATE"}}
    projected = PipelineOperationLogService.definition(json.dumps({"dsl": raw}))
    assert projected == {"components": {"Parser": {"obj": {"params": {"setups": fields}}}}, "variables": fields}
    assert PipelineOperationLogService.definition(raw) == PipelineOperationLogService.definition(projected) == projected
    assert raw["components"]["Parser"]["obj"]["params"]["outputs"]["json"]["value"] == "PRIVATE"


@pytest.mark.parametrize(("progress", "status"), [(0, TaskStatus.UNSTART), (0.25, "1"), (0.99, TaskStatus.RUNNING), (None, "5")])
def test_nonfinal_file_is_skipped_after_refresh(monkeypatch: pytest.MonkeyPatch, progress: float | None, status: str) -> None:
    db, saved = _stub_log_storage(monkeypatch)
    doc = _document()
    monkeypatch.setattr(DocumentService, "get_by_id", lambda *_: doc)

    def refresh(_db: Session, documents: list[dict[str, str]], **kwargs: object) -> None:
        assert documents == [{"id": "doc-1"}]
        doc.progress = progress
        doc.run = status

    monkeypatch.setattr(DocumentService, "update_progress_immediately", refresh)
    assert PipelineOperationLogService.create(db, "doc-1", "", PipelineTaskType.PARSE) is None
    assert saved == []


@pytest.mark.parametrize(("progress", "status"), [(0.3, TaskStatus.CANCEL), (0.4, "3"), (0, TaskStatus.FAIL), (-1, "1"), (1, TaskStatus.RUNNING)])
def test_terminal_progress_or_file_status_is_preserved(monkeypatch: pytest.MonkeyPatch, progress: float, status: str) -> None:
    db, saved = _stub_log_storage(monkeypatch)
    doc = _document(progress=progress)
    doc.run = status
    monkeypatch.setattr(DocumentService, "get_by_id", lambda *_: doc)
    monkeypatch.setattr(DocumentService, "update_progress_immediately", lambda *args, **kwargs: None)
    assert PipelineOperationLogService.create(db, "doc-1", "", PipelineTaskType.PARSE) is not None
    assert [(row["progress"], row["operation_status"]) for row in saved] == [(progress, status)]


@pytest.mark.parametrize("progress", [0, 0.4, 0.999])
def test_running_dataset_task_cannot_inherit_terminal_document(monkeypatch: pytest.MonkeyPatch, progress: float) -> None:
    db, saved = _stub_log_storage(monkeypatch)
    doc = _document()
    task = SimpleNamespace(id="task-1", doc_id=GRAPH_RAPTOR_FAKE_DOC_ID, task_type="graphrag", progress=progress, progress_msg="", begin_at=None, process_duration=0)
    monkeypatch.setattr(DocumentService, "get_by_id", lambda *_: doc)
    monkeypatch.setattr(TaskService, "get_by_id", lambda *_: task)
    monkeypatch.setattr(KnowledgebaseService, "update_by_id", lambda *_: pytest.fail("unfinished task changed finish time"))
    assert PipelineOperationLogService.create(db, GRAPH_RAPTOR_FAKE_DOC_ID, "", PipelineTaskType.GRAPH_RAG, "task-1", "doc-1") is None
    assert saved == []


def test_history_omits_only_index_vectors_at_any_depth_without_touching_snapshot() -> None:
    from copy import deepcopy

    fields = {"q_10_vec_alias": [1], "q_vec": "field", "q_-1_vec": [], "Q_33_vec": [2], "embedding_token_consumption": 32, "text": "q_4_vec"}
    params = {"fields": [{"q_10_vec": [0.2], "values": [{**fields, "q_1024_vec": [0.3]}]}]}
    source = {"components": {"Parser": {"obj": {"params": params}}}, "variables": {"q_12_vec": [2], "q_12_vector": 1}, "q_7_vec": [3], "path": ["Parser"]}
    before = deepcopy(source)
    result = PipelineOperationLogService.definition(source)
    assert result == {
        "components": {"Parser": {"obj": {"params": {"fields": [{"values": [fields]}]}}}},
        "variables": {"q_12_vector": 1},
        "path": ["Parser"],
    }
    assert PipelineOperationLogService.definition(result) == result
    assert source == before
