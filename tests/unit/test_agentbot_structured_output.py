"""Registered beta completion aggregation, framing and source ownership."""

import json
import sys
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.db import CanvasCategory
from api.db.db_models import UserCanvas
from api.utils.agent_completion import parse_agent_completion_chunk
from api.utils.api_utils import async_beta_token_required


def _frame(event: dict[str, Any]) -> str:
    return "data:" + json.dumps(event) + "\n\n"


def test_sse_multiline_data_and_metadata_are_decoded_without_losing_frames() -> None:
    chunk = ': heartbeat\r\n\r\nevent: message\r\nid: 1\r\nretry: 100\r\ndata: {"event":"message",\r\ndata: "data":{"content":"hello"}}\r\n\r\ndata:{"event":"message_end","data":{}}\r\n\r\ndata:[DONE]\r\n\r\n'
    assert parse_agent_completion_chunk(chunk) == [{"event": "message", "data": {"content": "hello"}}, {"event": "message_end", "data": {}}]


def _source(client: TestClient, monkeypatch: pytest.MonkeyPatch, chunks: list[Any], *, category: CanvasCategory = CanvasCategory.Agent, dsl: dict[str, Any] | None = None) -> dict[str, Any]:
    state: dict[str, Any] = {"closed": False}

    async def completion(**kwargs: Any) -> AsyncGenerator[Any, None]:
        state["request"] = kwargs
        try:
            for chunk in chunks:
                yield chunk
        finally:
            state["closed"] = True

    client.app.dependency_overrides[async_beta_token_required] = lambda: "tenant-unit"
    canvas = UserCanvas(id="agent-1", user_id="tenant-unit", canvas_category=category, dsl=dsl or {})
    monkeypatch.setattr(AsyncSession, "scalar", AsyncMock(return_value=canvas))
    monkeypatch.setattr(sys.modules["api.apps.restful_apis.bot"], "agent_completion", completion)
    return state


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("category", "dsl"),
    [(CanvasCategory.DataFlow, {}), (CanvasCategory.Agent, {"components": {"Parser:doc": {"obj": {"component_name": "Parser"}}}})],
    ids=["dataflow", "relabeled-dataflow"],
)
def test_beta_rejects_ingestion_before_starting_run(client: TestClient, monkeypatch: pytest.MonkeyPatch, stream: bool, category: CanvasCategory, dsl: dict[str, Any]) -> None:
    state = _source(client, monkeypatch, [], category=category, dsl=dsl)
    response = client.post("/api/v1/agentbots/agent-1/completions", json={"stream": stream, "query": "question"})
    assert response.status_code == 200 and response.json() == {"code": 102, "message": "Agent not found."}
    assert "request" not in state


@pytest.mark.parametrize("batch_frames", [False, True])
@pytest.mark.parametrize("terminal", ["workflow_finished", "user_inputs"])
def test_registered_beta_retains_structured_reference_trace_and_terminal(client: TestClient, monkeypatch: pytest.MonkeyPatch, batch_frames: bool, terminal: str) -> None:
    events = [
        {"event": "workflow_started", "data": {}},
        {"event": "message", "data": {"content": "full ", "reference": {"chunks": [1]}}},
        {"event": "node_finished", "data": {"component_id": "Agent:report", "outputs": {"structured": {"count": 2}}}},
        {"event": "node_finished", "data": {"component_id": "Agent:flag", "outputs": {"structured": False}}},
        {"event": "message", "data": {"content": "answer"}},
        {"event": terminal, "data": {"inputs": {"approval": {"type": "boolean"}}, "tips": "Approve", "reference": {"doc_aggs": [2]}}, "session_id": "session"},
    ]
    if terminal == "user_inputs":
        events.append({"event": "message_end", "data": {}, "session_id": "session"})
    chunks = [_frame(event) for event in events]
    if batch_frames:
        chunks = [": keepalive\n\n" + "".join(chunks) + "data:[DONE]\n\n"]
    state = _source(client, monkeypatch, chunks)
    response = client.post("/api/v1/agentbots/agent-1/completions?release=true", json={"query": "question", "stream": False, "return_trace": True})
    body = response.json()
    assert response.status_code == 200 and body["code"] == 0, body
    assert body["data"]["event"] == terminal and body["data"]["session_id"] == "session"
    data = body["data"]["data"]
    assert data["content"] == "full answer"
    assert data["reference"] == {"chunks": [1], "doc_aggs": [2]}
    assert data["structured"] == {"Agent:report": {"count": 2}, "Agent:flag": False}
    assert [item["component_id"] for item in data["trace"]] == ["Agent:report", "Agent:flag"]
    if terminal == "user_inputs":
        assert data["inputs"] == {"approval": {"type": "boolean"}} and data["tips"] == "Approve"
    else:
        assert "inputs" not in data and "tips" not in data
    assert state["closed"] and state["request"]["tenant_id"] == "tenant-unit" and state["request"]["release"] == "true"


@pytest.mark.parametrize("structured", [None, {}, [], False, 0, ""])
def test_registered_beta_keeps_explicit_structured_values(client: TestClient, monkeypatch: pytest.MonkeyPatch, structured: Any) -> None:
    state = _source(
        client,
        monkeypatch,
        [
            _frame({"event": "message", "data": {"content": "answer"}}),
            {"event": "node_finished", "data": {"component_id": "node", "outputs": {"structured": structured}}},
            _frame({"event": "message_end", "data": {}}),
        ],
    )
    response = client.post("/api/v1/agentbots/agent-1/completions", json={"stream": False})
    assert response.json()["code"] == 0
    result = response.json()["data"]["data"]
    assert result["structured"]["node"] == structured and type(result["structured"]["node"]) is type(structured)
    assert "trace" not in result and state["closed"]


def test_registered_beta_omits_structured_when_no_node_emits_it(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    state = _source(client, monkeypatch, [_frame({"event": "message", "data": {"content": "answer"}}), _frame({"event": "message_end", "data": {}})])
    response = client.post("/api/v1/agentbots/agent-1/completions", json={"stream": False, "release": False})
    assert response.json()["code"] == 0
    assert "structured" not in response.json()["data"]["data"]
    assert state["request"]["release"] is False and state["closed"]


@pytest.mark.parametrize("bad", ["data:broken\n\n", "data:[]\n\n", 'data:{"event":"message_end","data":false}\n\n', 'data:{"code":100,"message":"failed","data":false}\n\n', object()])
def test_registered_beta_bad_frame_after_output_fails_and_closes(client: TestClient, monkeypatch: pytest.MonkeyPatch, bad: Any) -> None:
    state = _source(client, monkeypatch, [_frame({"event": "message", "data": {"content": "tentative"}}), bad, _frame({"event": "message_end", "data": {}})])
    response = client.post("/api/v1/agentbots/agent-1/completions", json={"stream": False})
    assert response.json()["code"] != 0 and "data" not in response.json()
    assert state["closed"]


def test_registered_beta_streaming_preserves_frames_and_closes(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    frames = [_frame({"event": "node_finished", "data": {"component_id": "node", "outputs": {"structured": {"count": 2}}}}), _frame({"event": "message_end", "data": {}})]
    state = _source(client, monkeypatch, frames)
    response = client.post("/api/v1/agentbots/agent-1/completions", json={"stream": True})
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.text == "".join(frames) + "data:[DONE]\n\n" and state["closed"]


@pytest.mark.parametrize("stream", [False, True])
def test_shared_canvas_progress_filters_compact_and_batched_events(client: TestClient, monkeypatch: pytest.MonkeyPatch, stream: bool) -> None:
    events = [
        ("workflow_started", {"inputs": "secret"}),
        ("node_started", {"component_id": "agent", "thoughts": "secret"}),
        ("node_warning", {"detail": "secret"}),
        ("tool_call", {"call_id": "t", "args": {"prompt": "secret"}, "tool": "lookup"}),
        ("tool_result", {"call_id": "t", "error": "secret", "duration_ms": 9, "status": "failed"}),
        ("node_finished", {"component_id": "agent", "outputs": {"structured": False, "internal": "secret"}}),
        ("message", {"content": "answer"}),
        ("workflow_finished", {"outputs": "secret", "inputs": "secret"}),
        ("message_end", {"reference": {"chunks": [1]}}),
    ]
    batch = "".join("data:" + json.dumps({"event": kind, "session_id": "s", "private": "secret", "data": data}, separators=(",", ":")) + "\n\n" for kind, data in events)
    state = _source(client, monkeypatch, [batch, "data: [DONE]\n\n", "data:[DONE]\n\n"])
    response = client.post("/api/v1/agentbots/agent-1/completions", json={"stream": stream, "return_trace": True})
    assert state["closed"] and "secret" not in response.text
    if stream:
        assert response.text.endswith("data:[DONE]\n\n") and response.text.count("[DONE]") == 1
        public = parse_agent_completion_chunk(response.text)
        assert [e["event"] for e in public] == [name for name, _ in events if name != "node_warning"]
        assert public[2]["data"] == {"call_id": "t", "tool": "lookup"}
        assert public[3]["data"] == {"call_id": "t", "status": "failed", "duration_ms": 9}
        assert public[4]["data"]["outputs"] == {"structured": False}
    else:
        payload = response.json()["data"]["data"]
        assert payload["structured"] == {"agent": False} and payload["content"] == "answer"
        assert payload["reference"] == {"chunks": [1]} and len(payload["trace"]) == 1


@pytest.mark.parametrize("failure", ["", "data:broken\n\n", _frame({"event": "error", "message": "secret", "session_id": "s"})])
def test_shared_agent_failure_never_emits_completion_marker(client: TestClient, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    chunks = [_frame({"event": "message", "data": {"content": "partial"}}), failure]
    state = _source(client, monkeypatch, chunks)
    response = client.post("/api/v1/agentbots/agent-1/completions", json={"stream": True})
    assert state["closed"] and "[DONE]" not in response.text and "secret" not in response.text
    frames = parse_agent_completion_chunk(response.text)
    assert [row["event"] for row in frames] == ["message", "error"] and frames[-1]["code"] != 0
