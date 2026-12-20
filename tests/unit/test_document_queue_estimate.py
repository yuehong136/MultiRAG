"""Queue estimates are per priority, scoped to one session and best effort."""

from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from api.db.services import document_service as service


@pytest.mark.parametrize(("lag", "pending", "expected"), [(100, 5, 5), (7, 0, 0), (2, 9, 2), (7, None, 7), (None, 5, 0), (0, 5, 0), (-1, 5, 0)])
def test_queue_lag_cap_and_no_backlog_shortcut(monkeypatch: pytest.MonkeyPatch, lag: int | None, pending: int | None, expected: int) -> None:
    db = MagicMock(spec=Session)
    count = Mock(return_value=pending)
    monkeypatch.setattr(service, "get_pending_task_count", count)
    monkeypatch.setattr(service.REDIS_CONN, "queue_info", lambda *args: {"lag": lag})
    assert service.get_queue_length(db, 1) == expected
    if lag and lag > 0:
        count.assert_called_once_with(db, 1)
    else:
        count.assert_not_called()


def test_session_and_priority_scope_expiry_and_failure_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Mock(return_value=10)
    monkeypatch.setattr(service, "time", Mock(monotonic=clock))
    first, second = MagicMock(spec=Session), MagicMock(spec=Session)
    first.info, second.info = {}, {}
    first.scalar.side_effect = [4, 3, OperationalError("count failed", {}, Exception()), 2]
    second.scalar.return_value = 1
    assert service.get_pending_task_count(first, 1) == service.get_pending_task_count(first, 1) == 4
    assert service.get_pending_task_count(first, 0) == 3
    assert service.get_pending_task_count(second, 1) == 1
    clock.return_value += 4
    assert service.get_pending_task_count(first, 1) is None
    assert service.get_pending_task_count(first, 1) == 2
    assert first.begin_nested.call_count == 4
    first.rollback.assert_not_called()
