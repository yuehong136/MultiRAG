"""Worker checkpoint boundaries and settings used by the real store paths."""

from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

from api.db.services import document_status_service
from common import settings
from common.exceptions import TaskCanceledException
from core.svr import task_executor


@pytest.mark.parametrize(("raw", "size"), [(None, 32), ("1", 1), ("40", 40), ("512", 512)])
def test_worker_bulk_size(monkeypatch: pytest.MonkeyPatch, raw: str | None, size: int) -> None:
    if raw is None:
        monkeypatch.delenv("DOC_BULK_SIZE", raising=False)
    else:
        monkeypatch.setenv("DOC_BULK_SIZE", raw)
    assert settings.DOC_BULK_SIZE == size


@pytest.mark.parametrize("raw", ["0", "-32", "2.5", "wrong"])
def test_invalid_bulk_size_fails_before_any_insert(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("DOC_BULK_SIZE", raw)
    with pytest.raises(ValueError):
        _ = settings.DOC_BULK_SIZE


@pytest.mark.parametrize(("size", "lengths"), [(32, [256, 256, 3]), (40, [240, 240, 35]), (300, [300, 215])])
async def test_checkpoint_registers_all_completed_special_product_ids(db: Session, monkeypatch: pytest.MonkeyPatch, size: int, lengths: list[int]) -> None:
    checkpoints: list[int] = []
    saved: list[list[str]] = []
    progress: list[float] = []
    rows = [{"id": f"key{i}", "doc_id": task_executor.GRAPH_RAPTOR_FAKE_DOC_ID} for i in range(515)]

    def write(bind: Any, batch: list[dict[str, Any]], *args: Any, bulk_size: int, attempted_ids: list[str]) -> None:
        assert bulk_size == size
        checkpoints.append(len(batch))
        attempted_ids.extend(row["id"] for row in batch)

    monkeypatch.setattr(task_executor, "has_canceled", lambda _: False)
    # The writer double handles no SQL. Keep the real Session for the worker.
    monkeypatch.setattr(db, "get_bind", lambda: None)
    monkeypatch.setattr(task_executor, "insert_source_chunks", write)
    monkeypatch.setattr(settings, "DOC_BULK_SIZE", size)
    monkeypatch.setattr(task_executor.TaskService, "update_chunk_ids", lambda db, tid, keys: saved.append(keys.split()))
    assert await task_executor.insert_chunks(db, "task", "tenant", "kb", rows, lambda prog, msg: progress.append(prog), "index", {"fields": []})
    assert checkpoints == lengths
    for n, ids in enumerate(saved, start=1):
        assert ids == [row["id"] for row in rows[: sum(lengths[:n])]]
    assert len(saved) == len(progress) == len(lengths)
    assert progress[-1] == pytest.approx(0.9)


def test_cancel_is_not_retried_under_the_ownership_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    store = Mock()
    store.insert.side_effect = TaskCanceledException("canceled")
    monkeypatch.setattr(settings, "docStoreConn", store)
    with pytest.raises(TaskCanceledException):
        document_status_service._insert_with_retry([{"id": "c"}], "index", "kb", deferred=False, attempts=3)
    store.insert.assert_called_once()
