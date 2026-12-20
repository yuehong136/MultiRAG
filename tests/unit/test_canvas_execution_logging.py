import json
import logging

import pytest

from agent.canvas import Canvas
from agent.component.message import Message
from core.utils.redis_conn import REDIS_CONN
from tests.support.agent_update_release import message_dsl


async def test_canvas_debug_records_progress_without_content(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    canvas = Canvas(json.dumps(message_dsl("{sys.query}")), tenant_id="user")
    try:
        with caplog.at_level(logging.DEBUG, logger="agent"):
            events = [event async for event in canvas.run(query="private-query")]
        assert events[-1]["event"] == "workflow_finished"
        assert any(event["data"]["content"] == "private-query" for event in events if event["event"] == "message")
        for event_type in ("node_started", "node_finished"):
            events_for_node = [event["data"]["inputs"] for event in events if event["event"] == event_type]
            assert any(inputs.get("sys.query") == "private-query" for inputs in events_for_node)
        logs = [record.getMessage() for record in caplog.records if record.name.startswith("agent.")]
        assert all("private-query" not in line for line in logs)
        for part in ("Workflow started", "Invoking component", "Resolving inputs", "Component finished"):
            assert any(part in line for line in logs)
    finally:
        canvas._thread_pool.shutdown(wait=True)


def test_message_replaces_literal_values_without_regex_or_null_substitution() -> None:
    assert Message._apply_kwargs("a.b axb maybe flag", {"a.b": 0, "maybe": None, "flag": False}) == "0 axb maybe False"
