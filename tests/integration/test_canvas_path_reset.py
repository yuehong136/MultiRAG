"""Authenticated HTTP with real Canvas, PostgreSQL sessions and Redis replicas."""

import json
from typing import Any

import pytest
import uvicorn  # noqa: F401 -- initialize before legacy Canvas asyncio compatibility
from sqlalchemy.orm import Session

from agent.component.message import Message
from api.apps.services.canvas_replica_service import CanvasReplicaService
from api.db.db_models import API4Conversation
from tests.support.agent_update_release import read_state, sse_events
from tests.support.agent_update_release import release_api as release_api
from tests.support.canvas_path_reset import dag_dsl, paused_dsl, paused_loop_dsl


def saved_dsl(env: dict[str, Any], agent_id: str, session_id: str | None, caller: int = 0) -> dict[str, Any]:
    if session_id:
        with Session(env["engine"]) as db:
            conversation = db.get(API4Conversation, session_id)
            assert conversation is not None and not conversation.errors
            value = conversation.dsl
    else:
        replica = CanvasReplicaService.load_for_run(agent_id, env["owners"][0], env["owners"][caller])
        assert replica is not None
        value = replica["dsl"]
    return json.loads(value) if isinstance(value, str) else value


def output(dsl: dict[str, Any], node: str, key: str = "content") -> Any:
    return dsl["components"][node]["obj"]["params"]["outputs"].get(key, {}).get("value")


def run(env: dict[str, Any], request: dict[str, Any], *, caller: int = 0) -> dict[str, Any]:
    response = env["client"].post(f"{env['base']}/api/v1/agents/chat/completions", headers={"Authorization": f"Bearer {env['jwts'][caller]}"}, json=request, timeout=30)
    assert response.status_code == 200, response.text
    if request.get("stream"):
        events = sse_events(response.text)
        assert response.text.endswith("data:[DONE]\n\n"), response.text
        assert not any(event.get("event") == "error" or event.get("code", 0) != 0 for event in events), response.text
        terminal = [event for event in events if event.get("event") in {"user_inputs", "workflow_finished"}]
        assert len(terminal) == 1, response.text
        return terminal[0]
    body = response.json()
    assert body["retcode"] == 0, response.text
    return body["data"]


@pytest.mark.parametrize("surface", ["session", "runtime"])
@pytest.mark.parametrize("stream", [False, True])
def test_http_two_pauses_preserve_durable_outputs_and_isolation(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, surface: str, stream: bool) -> None:
    env = release_api
    created = env["client"].post(f"{env['base']}/api/v1/agents", json={"title": "Two pauses", "dsl": paused_dsl()}, timeout=30)
    assert created.status_code == 200 and created.json()["retcode"] == 0, created.text
    agent_id = created.json()["data"]["id"]
    session_id = None
    other_session_id = None
    if surface == "session":
        sessions = []
        for _ in range(2):
            response = env["client"].post(f"{env['base']}/api/v1/agents/{agent_id}/sessions", json={}, timeout=30)
            assert response.status_code == 200 and response.json()["retcode"] == 0, response.text
            sessions.append(response.json()["data"]["id"])
        session_id, other_session_id = sessions
        assert session_id != other_session_id
        fresh = saved_dsl(env, agent_id, other_session_id)
        assert fresh["path"] == [] and fresh["history"] == []
        assert output(fresh, "Message:unvisited") is None
    before = read_state(env, agent_id)
    calls: list[tuple[str, str]] = []
    original = Message._invoke_async

    async def track(self: Message, **kwargs: Any) -> None:
        calls.append((self._id, self._canvas.globals["sys.query"]))
        await original(self, **kwargs)

    monkeypatch.setattr(Message, "_invoke_async", track)
    request: dict[str, Any] = {"agent_id": agent_id, "query": "owner email", "stream": stream}
    if session_id:
        request["session_id"] = session_id
    first = run(env, request)
    assert first["event"] == "user_inputs" and first["data"]["tips"] == "Approve Draft:owner email"
    first_state = saved_dsl(env, agent_id, session_id)
    assert first_state["path"] == ["UserFillUp:first"] and output(first_state, "Message:draft") == "Draft:owner email"

    denied = env["client"].post(f"{env['base']}/api/v1/agents/chat/completions", headers={"Authorization": f"Bearer {env['foreign_jwt']}"}, json=request, timeout=30)
    assert denied.status_code == (403 if session_id else 200) and denied.json()["retcode"] == 103, denied.text
    assert saved_dsl(env, agent_id, session_id) == first_state

    # Interleave another session, or another owner-scoped runtime user ID.
    other_request = {**request, "query": "other email"}
    if other_session_id:
        other_request["session_id"] = other_session_id
    else:
        other_request["user_id"] = env["owners"][1]
    other = run(env, other_request)
    assert other["event"] == "user_inputs" and other["data"]["tips"] == "Approve Draft:other email"
    other_state = saved_dsl(env, agent_id, other_session_id, caller=0 if session_id else 1)
    assert output(other_state, "Message:draft") == "Draft:other email"
    assert saved_dsl(env, agent_id, session_id) == first_state

    second = run(env, {**request, "query": "approve", "inputs": {"approval": {"type": "line", "value": "yes"}}})
    assert second["event"] == "user_inputs" and second["data"]["tips"] == "Deliver Draft:owner email/yes"
    second_state = saved_dsl(env, agent_id, session_id)
    assert second_state["path"] == ["UserFillUp:second"]
    assert output(second_state, "Message:draft") == "Draft:owner email" and output(second_state, "UserFillUp:first", "approval") == "yes"
    final = run(env, {**request, "query": "deliver", "inputs": {"delivery": {"type": "line", "value": "sent"}}})
    assert final["event"] == ("message_end" if session_id and not stream else "workflow_finished")
    final_state = saved_dsl(env, agent_id, session_id)
    expected = "Draft:owner email/yes/Draft:owner email/yes/sent"
    assert output(final_state, "Message:answer") == expected
    assert output(final_state, "Message:unvisited") == output(first_state, "Message:unvisited")
    assert final_state["globals"]["sys.conversation_turns"] == 3
    assert calls == [("Message:draft", "owner email"), ("Message:draft", "other email"), ("Message:approved", "approve"), ("Message:answer", "deliver")]
    assert saved_dsl(env, agent_id, other_session_id, caller=0 if session_id else 1) == other_state
    assert read_state(env, agent_id) == before

    # Debug and explicit draft reset keep their existing full-reset scope.
    debug = env["client"].post(f"{env['base']}/api/v1/agents/{agent_id}/components/Message:draft/debug", json={"params": {}}, timeout=30)
    assert debug.status_code == 200 and debug.json()["retcode"] == 0, debug.text
    assert saved_dsl(env, agent_id, session_id) == final_state
    reset = env["client"].post(f"{env['base']}/api/v1/agents/{agent_id}/reset", json={}, timeout=30)
    assert reset.status_code == 200 and reset.json()["retcode"] == 0, reset.text
    reset_state = read_state(env, agent_id)["dsl"]
    assert reset_state["path"] == [] and output(reset_state, "Message:unvisited") is None
    assert saved_dsl(env, agent_id, session_id) == final_state
    assert saved_dsl(env, agent_id, other_session_id, caller=0 if session_id else 1) == other_state


@pytest.mark.parametrize("surface", ["session", "runtime"])
def test_http_loop_pauses_after_each_iteration_and_stops_at_limit(release_api: dict[str, Any], surface: str) -> None:
    env = release_api
    created = env["client"].post(f"{env['base']}/api/v1/agents", json={"title": "Loop form", "dsl": paused_loop_dsl()}, timeout=30)
    assert created.status_code == 200 and created.json()["retcode"] == 0, created.text
    agent_id = created.json()["data"]["id"]
    request: dict[str, Any] = {"agent_id": agent_id, "query": "start", "stream": True}
    if surface == "session":
        response = env["client"].post(f"{env['base']}/api/v1/agents/{agent_id}/sessions", json={}, timeout=30)
        assert response.status_code == 200 and response.json()["retcode"] == 0, response.text
        request["session_id"] = response.json()["data"]["id"]
    for turn, answer in enumerate(("first", "second"), start=1):
        pending = run(env, request)
        assert pending["event"] == "user_inputs"
        assert set(pending["data"]["inputs"]) == {"answer"}
        assert pending["data"]["inputs"]["answer"]["value"] is None
        stored = saved_dsl(env, agent_id, request.get("session_id"))
        assert stored["path"] == ["UserFillUp:answer"]
        assert output(stored, "LoopItem:step", "_loop_iteration") == turn
        request.update(query="reply", inputs={"answer": {"type": "line", "value": answer}, "sibling": {"type": "line", "value": "unrelated"}})
    assert run(env, request)["event"] == "workflow_finished"
    stored = saved_dsl(env, agent_id, request.get("session_id"))
    assert output(stored, "Message:result") == "Result: second"
    assert output(stored, "UserFillUp:answer", "answer") == "second"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("surface", ["session", "runtime"])
@pytest.mark.parametrize("shape", ["duplicate", "swapped", "baseline", "drafts", "deep"])
def test_http_dag_answers_and_saved_history(release_api: dict[str, Any], stream: bool, surface: str, shape: str) -> None:
    env = release_api
    a, b, c, join, draft = (f"VariableAssigner:{name}" for name in ("a", "b", "c", "join", "draft"))
    last, other = "Message:answer", "Message:other"
    edges = {"begin": [a, b], a: [last, other], b: [last], last: [], other: []}
    terminals = [other, last]
    if shape == "swapped":
        edges[a], edges[b] = [last], [last, other]
        terminals = [last, other]
    elif shape == "baseline":
        edges[a], edges[b] = [last], [other]
        terminals = [last, other]
    elif shape == "drafts":
        edges = {"begin": [a], a: [join], draft: [join], c: [], join: [last], last: []}
        terminals = [last]
    elif shape == "deep":
        edges = {"begin": [a, b], a: [join], b: [c], c: [join], join: [last], last: []}
        terminals = [last]
    dsl = dag_dsl(edges)
    created = env["client"].post(f"{env['base']}/api/v1/agents", json={"title": "DAG", "dsl": dsl}, timeout=30)
    assert created.status_code == 200 and created.json()["retcode"] == 0, created.text
    agent_id = created.json()["data"]["id"]
    before = read_state(env, agent_id)
    assert {node: component["downstream"] for node, component in before["dsl"]["components"].items()} == edges
    request: dict[str, Any] = {"agent_id": agent_id, "query": "run", "stream": stream}
    if surface == "session":
        response = env["client"].post(f"{env['base']}/api/v1/agents/{agent_id}/sessions", json={}, timeout=30)
        assert response.status_code == 200 and response.json()["retcode"] == 0, response.text
        request["session_id"] = response.json()["data"]["id"]
    answer = "".join(node.split(":")[1] for node in terminals)
    expected = terminals[-1].split(":")[1]
    if stream:
        response = env["client"].post(f"{env['base']}/api/v1/agents/chat/completions", json=request, timeout=30)
        assert response.status_code == 200 and response.text.endswith("data:[DONE]\n\n"), response.text
        events = sse_events(response.text)
        assert not any(event.get("event") == "error" for event in events)
        (result,) = [event for event in events if event.get("event") == "workflow_finished"]
        assert result["data"]["outputs"]["content"] == expected
        assert "".join(event["data"]["content"] for event in events if event.get("event") == "message") == answer
        assert sum(event.get("event") == "message_end" for event in events) == len(terminals)
    else:
        result = run(env, request)
        assert result["event"] == ("message_end" if surface == "session" else "workflow_finished")
        assert result["data"]["content"] == answer
    stored = saved_dsl(env, agent_id, request.get("session_id"))
    assert stored["path"][-len(terminals) :] == terminals
    assert len(stored["path"]) == len(set(stored["path"]))
    if stream:
        for kind in ("node_started", "node_finished"):
            assert [event["data"]["component_id"] for event in events if event.get("event") == kind] == stored["path"]
    if join in edges:
        assert stored["globals"]["env.join"] == 1
    if shape == "drafts":
        assert stored["path"] == ["begin", a, join, last]
        assert stored["globals"]["env.draft"] == stored["globals"]["env.c"] == 0
    assert stored["history"][-1][1]["content"] == expected
    assert stored["globals"]["sys.history"][-1] == f"assistant: {stored['history'][-1][1]}"
    with Session(env["engine"]) as db:
        conversation = db.get(API4Conversation, result["session_id"])
        assert conversation is not None and not conversation.errors
        assert conversation.message and conversation.message[-1]["content"] == answer
        assert (json.loads(conversation.dsl) if isinstance(conversation.dsl, str) else conversation.dsl) == stored
    assert read_state(env, agent_id) == before


@pytest.mark.parametrize("stream", [False, True])
def test_http_dag_unreachable_input_cannot_commit_success(release_api: dict[str, Any], stream: bool) -> None:
    env = release_api
    dsl = dag_dsl({"begin": ["Message:answer"], "Message:answer": [], "Message:draft": []})
    dsl["components"]["Message:answer"]["obj"]["params"]["content"] = ["{Message:draft@content}"]
    created = env["client"].post(f"{env['base']}/api/v1/agents", json={"title": "Missing dependency", "dsl": dsl}, timeout=30)
    assert created.status_code == 200 and created.json()["retcode"] == 0, created.text
    agent_id = created.json()["data"]["id"]
    before = read_state(env, agent_id)
    new_session = env["client"].post(f"{env['base']}/api/v1/agents/{agent_id}/sessions", json={}, timeout=30)
    assert new_session.status_code == 200 and new_session.json()["retcode"] == 0, new_session.text
    session_id = new_session.json()["data"]["id"]
    request = {"agent_id": agent_id, "session_id": session_id, "query": "invalid", "stream": stream}
    response = env["client"].post(f"{env['base']}/api/v1/agents/chat/completions", json=request, timeout=30)
    if stream:
        events = sse_events(response.text)
        assert any(event.get("event") == "error" for event in events) and "[DONE]" not in response.text
        assert not any(event.get("event") in {"message", "message_end", "workflow_finished"} for event in events)
    else:
        assert response.json()["retcode"] != 0 and not response.json().get("data")
    with Session(env["engine"]) as db:
        conversation = db.get(API4Conversation, session_id)
        assert conversation is not None and conversation.errors
        assert conversation.message and conversation.message[-1]["role"] == "user"
    assert read_state(env, agent_id) == before
