"""Progress-only events retain cancellation and SQL progress without creating log lines."""

from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from common.exceptions import TaskCanceledException
from core.flow import pipeline


@pytest.mark.parametrize("blank", ["", " \n\t"])
def test_progress_without_message_updates_only_the_task(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    db, update, cache = Mock(), Mock(), Mock()
    monkeypatch.setattr(pipeline, "db_connection", lambda: nullcontext(db))
    monkeypatch.setattr(pipeline.TaskService, "update_progress", update)
    monkeypatch.setattr(pipeline, "REDIS_CONN", cache)
    monkeypatch.setattr(pipeline, "has_canceled", lambda task: False)
    flow = pipeline.Pipeline.__new__(pipeline.Pipeline)
    flow._flow_id, flow.task_id, flow._doc_id = "flow", "task", "doc"
    flow._debug, flow._indices, flow._progress = False, {"Embed": 0}, {}
    flow.components = {"Embed": {}}
    monkeypatch.setattr(flow, "get_component_name", lambda name: name)
    monkeypatch.setattr(flow, "fetch_logs", lambda: [])
    flow.callback("Embed", 0.5, blank)
    update.assert_called_once_with(db, "task", {"progress": 0.4})
    db.commit.assert_called_once()
    cache.set_obj.assert_not_called()
    flow.callback("Embed", 0.6, "Written")
    assert update.call_args.args[-1]["progress_msg"].endswith("[Embed] Written")
    assert [entry["message"] for entry in cache.set_obj.call_args.args[1][0]["trace"]] == ["Written"]
    monkeypatch.setattr(pipeline, "has_canceled", lambda task: True)
    with pytest.raises(TaskCanceledException, match="CANCEL"):
        flow.callback("Embed", 0.7, blank)
    assert update.call_args.args[-1]["progress"] == -1
    assert cache.set_obj.call_args.args[1][0]["trace"][0]["phase"] == "error"
