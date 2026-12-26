"""Only builtin execution selects a decoder for media in a mixed dataset."""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.orm import Session

from api.db.services.document_service import DocumentService
from api.db.services.task_service import prepare_parse_tasks
from core.svr import task_executor


@pytest.mark.parametrize(
    ("kind", "name", "reader"),
    [("visual", "photo.png", "picture"), ("aural", "audio.mp3", "audio"), ("doc", "slides.PPTX", "presentation"), ("doc", "mail.eml", "email"), ("doc", "chapter.txt", "book")],
)
async def test_worker_dispatches_media_without_changing_the_snapshot(db: Session, monkeypatch: pytest.MonkeyPatch, kind: str, name: str, reader: str) -> None:
    task: dict[str, Any] = {
        "id": "task",
        "doc_id": "document",
        "kb_id": "dataset",
        "from_page": 0,
        "to_page": 1,
        "tenant_id": "tenant",
        "language": "Chinese",
        "llm_id": "tenant-model",
        "name": name,
        "type": kind,
        "parser_id": "book",
        "parser_config": {"chunk_token_num": 384},
    }
    build = AsyncMock(return_value=[])
    monkeypatch.setattr(task_executor, "build_chunks", build)
    monkeypatch.setattr(task_executor, "_compile_document", AsyncMock())
    monkeypatch.setattr(task_executor, "has_canceled", lambda _: False)
    monkeypatch.setattr(task_executor, "set_progress", lambda *args, **kwargs: None)
    await task_executor.do_handle_task(db, task)
    build.assert_awaited_once()
    actual = build.await_args.args[0]
    assert actual["parser_id"] == reader and actual["parser_config"] == {"chunk_token_num": 384}
    assert task["parser_id"] == "book" and "kb_llm_id" not in task


def test_table_dataset_does_not_create_spreadsheet_row_tasks_for_audio(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    doc = {"name": "audio.mp3", "type": "aural", "id": "document", "parser_id": "table"}
    monkeypatch.setattr(DocumentService, "get_chunking_config", lambda *_: {"parser_id": "table", "parser_config": {"table_column_names": ["value"]}})
    tasks, config = prepare_parse_tasks(db, doc, "bucket", doc["name"], 0)
    assert len(tasks) == 1 and tasks[0]["doc_id"] == doc["id"]
    assert config["parser_config"] == {"table_column_names": ["value"]}
    assert doc["parser_id"] == "table"
