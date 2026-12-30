"""Progress-only events retain cancellation and SQL progress without creating log lines."""

from contextlib import nullcontext
from copy import deepcopy
from unittest.mock import Mock

import pytest

from common.exceptions import TaskCanceledException
from common.pipeline_output import remove_embedding_vectors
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


def test_preview_strips_nested_vectors_but_keeps_configuration_and_source() -> None:
    labels = {"feature": "size", "embedding": "model", "vector": {"name": "custom"}, "q_8_vector": [1], "flags": [True]}
    row = {**labels, "q_1024_vec": [1.0], "nested": [{"vector": [2], "embedding": [[1.5, -3]], "feature": [], "q_vec": [0], "text": "中文"}]}
    source = deepcopy(row)
    preview = pipeline.Pipeline.redact_sensitive_data(row)
    remove_embedding_vectors(preview, preview=True)
    assert preview == {**labels, "nested": [{"text": "中文"}]}
    assert row == source
    remove_embedding_vectors(row)
    assert row == {k: v for k, v in source.items() if k != "q_1024_vec"}
