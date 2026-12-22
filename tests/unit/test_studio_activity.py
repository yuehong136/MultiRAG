from datetime import UTC, datetime

import pytest

from api.db.db_models import StudioMission
from api.db.services import studio_activity as activity
from api.media.studio_protocol import StudioError


def test_tail_cursor_does_not_reconstruct_old_transitions_or_echo_future_receipt_fields() -> None:
    row = StudioMission(id="a" * 32, revision_id="b" * 32, receipt={"commands": {"private": "never"}}, updated_at=datetime.now(UTC))
    branch = "c" * 32
    assert activity.read(row, branch, 0)["events"] == []
    for i in range(activity.LIMIT + 2):
        row.state = "paused" if i % 2 else "queued"
        activity.record(row, resumed=False)
        activity.record(row, resumed=False)
    tail = activity.read(row, branch, 0)
    assert tail["cursor"] == activity.LIMIT + 2
    assert tail["truncated"] and len(tail["events"]) == activity.LIMIT
    assert not activity.read(row, branch, 2)["truncated"]
    row.receipt["events"][-1]["untrusted"] = "private"
    page = activity.read(row, branch, activity.LIMIT + 1)
    assert "private" not in str(page) and len(page["events"]) == 1
    with pytest.raises(StudioError, match="run_changed"):
        activity.read(row, branch, -1)
