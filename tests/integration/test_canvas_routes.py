"""Authenticated dynamic routes, pause checkpoints and SQL / draft state."""

import json
from collections import Counter
from typing import Any

import pytest
import uvicorn  # noqa: F401 -- initialize before legacy Canvas asyncio compatibility
from sqlalchemy import select
from sqlalchemy.orm import Session

from agent.component.variable_assigner import VariableAssigner
from api.apps.services.canvas_replica_service import CanvasReplicaService
from api.db.db_models import API4Conversation
from tests.support.agent_update_release import read_state, sse_events
from tests.support.agent_update_release import release_api as release_api
from tests.support.canvas_routes import ANSWER, DRAFT, FORM, JOIN, LOOP, C, X, parallel_loop_dsl, route_dsl, stream_route
from tests.support.deferred_message import FIRST, Probe


@pytest.mark.parametrize(
    "case", ["deep", "wide", "late", "success", "exception", "pause", "loop", "pause-loop", "pause-iteration", "exit", "stale", "stale-resume", "parallel-pause-loop", "parallel-pause-iteration"]
)
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("surface", ["draft", "session"])
@pytest.mark.parametrize("stream", [True, False])
def test_dynamic_completion(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, case: str, reverse: bool, surface: str, stream: bool) -> None:
    env = release_api
    url = f"{env['base']}/api/v1/agents"
    parallel = case.startswith("parallel-pause")
    graph = parallel_loop_dsl(case.endswith("iteration"), reverse) if parallel else route_dsl(case, reverse)
    agent = env["client"].post(url, json={"title": case, "dsl": graph}, timeout=30).json()["data"]["id"]
    request: dict[str, Any] = {"agent_id": agent, "query": "run", "stream": stream}
    if surface == "session":
        request["session_id"] = env["client"].post(f"{url}/{agent}/sessions", json={}, timeout=30).json()["data"]["id"]

    def replica() -> Any:
        return CanvasReplicaService.load_for_run(agent, env["owners"][0], env["owners"][0])

    before, old_replica = read_state(env, agent), replica()
    calls: list[str] = []
    original = VariableAssigner._invoke

    def track(self: VariableAssigner, **kwargs: Any) -> None:
        calls.append(self._id)
        assert len(calls) <= 20, "A two-round workflow exceeded its invocation bound"
        original(self, **kwargs)

    monkeypatch.setattr(VariableAssigner, "_invoke", track)
    turns = 2 if case in {"loop", "pause-loop", "pause-iteration"} else 1
    pauses = turns if "pause" in case or case == "stale-resume" else 0
    starts: list[str] = []
    finishes: list[str] = []
    checkpoint = old_replica
    for i in range(pauses + 1):
        if i:
            request.update(query="run", inputs={"confirm": {"type": "line", "value": str(i)}})
        answer = env["client"].post(url + "/chat/completions", json=request, timeout=30)
        assert answer.status_code == 200 and "inactive-preview" not in answer.text
        with Session(env["engine"]) as db:
            if surface == "session":
                row = db.get(API4Conversation, request["session_id"])
            else:
                row = db.scalars(select(API4Conversation).where(API4Conversation.dialog_id == agent).order_by(API4Conversation.create_time.desc())).first()
            assert row is not None
            state = json.loads(row.dsl) if isinstance(row.dsl, str) else row.dsl
            error, messages = row.errors, row.message
        assert read_state(env, agent) == before
        if surface == "session":
            assert replica() == old_replica
        if stream:
            frames = sse_events(answer.text)
            events = [ev.get("event") for ev in frames]
            starts.extend(ev["data"]["component_id"] for ev in frames if ev.get("event") == "node_started")
            finishes.extend(ev["data"]["component_id"] for ev in frames if ev.get("event") == "node_finished")
        if i == pauses and case.startswith("stale"):
            if surface == "draft":
                # Only the last committed pause, never the failed attempt.
                assert replica() == checkpoint
            assert error and messages[-1]["role"] == "user"
            assert all(role != "assistant" for role, _ in state["history"])
            assert state["globals"]["env.join"] == 0 and C not in calls and C not in starts and JOIN not in calls
            if stream:
                assert events.count("error") == 1 and not set(events) & {"message", "workflow_finished", "message_end"} and "[DONE]" not in answer.text
            else:
                assert answer.json()["retcode"] != 0
            return
        assert not error
        if surface == "draft":
            checkpoint = replica()
            assert checkpoint["dsl"] == state
        if stream:
            assert events.count("user_inputs" if i < pauses else "workflow_finished") == 1
            assert "error" not in events and answer.text.count("[DONE]") == 1
        else:
            assert answer.json()["retcode"] == 0
        if i < pauses:
            assert state["path"][0] == FORM and calls.count(JOIN) == i
            assert state["globals"]["env.join"] == i
    assert calls.count(JOIN) == turns == state["globals"]["env.join"]
    assert state["history"][-1][0] == "assistant"
    expected = "total=2/1" if parallel else f"visited={turns}"
    assert state["history"][-1][1]["content"] == expected
    assert messages[-1]["role"] == "assistant" and messages[-1]["content"].endswith(expected)
    if parallel:
        assert calls.count(X) == 2 and state["globals"]["env.extra"] == 2
        if case.endswith("iteration"):
            assert json.dumps(state["components"][LOOP]["obj"]["params"]["outputs"]["seen"]["value"]) == "[0, false]"
    if stream:
        assert Counter(starts) == Counter(finishes)
        assert starts.count(JOIN) == turns and starts.count(ANSWER) == 1
        assert starts.count(DRAFT) == int(case == "success")


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
@pytest.mark.parametrize("parallel", [True, False])
@pytest.mark.parametrize("surface", ["draft", "session"])
@pytest.mark.parametrize("stream", [True, False])
def test_model_across_pause(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kind: str, parallel: bool, surface: str, stream: bool) -> None:
    env = release_api
    probe = Probe(monkeypatch, "single")
    url = env["base"] + "/api/v1/agents"
    agent = env["client"].post(url, json={"title": "stream pause", "dsl": stream_route(kind, parallel)}, timeout=30).json()["data"]["id"]
    payload: dict[str, Any] = {"agent_id": agent, "query": "run", "stream": stream}
    if surface == "session":
        payload["session_id"] = env["client"].post(f"{url}/{agent}/sessions", json={}, timeout=30).json()["data"]["id"]
    source = kind + ":source"
    before = read_state(env, agent)
    owner = env["owners"][0]
    copy = CanvasReplicaService.load_for_run(agent, owner, owner)
    events: list[dict[str, Any]] = []
    for index in range(2):
        if index:
            payload.update(inputs={"confirm": {"type": "line", "value": "continue"}})
        response = env["client"].post(url + "/chat/completions", json=payload, timeout=30)
        assert response.status_code == 200 and "functools.partial" not in response.text
        if stream:
            frames = sse_events(response.text)
            assert [e["event"] for e in frames].count("workflow_finished" if index else "user_inputs") == 1
            assert response.text.count("[DONE]") == 1 and not any(e["event"] == "error" for e in frames)
            events.extend(frames)
        else:
            assert response.json()["retcode"] == 0
        assert read_state(env, agent) == before
        with Session(env["engine"]) as db:
            row = db.scalars(select(API4Conversation).where(API4Conversation.dialog_id == agent).order_by(API4Conversation.create_time.desc())).first()
            assert row is not None and not row.errors
            state = json.loads(row.dsl) if isinstance(row.dsl, str) else row.dsl
            # Existing DSLs may keep a stream type label after consumption.
            # The persisted content itself must be complete at either checkpoint.
            if index or parallel:
                assert state["components"][source]["obj"]["params"]["outputs"]["content"]["value"] == "alpha-beta"
            if index:
                assert row.message[-1]["content"] == "A[alpha-beta]"
                assert state["history"][-1][1]["content"] == "A[alpha-beta]"
            else:
                assert state["path"][0] == FORM and row.message[-1]["runtime_pause"]
                assert probe.calls == (["eager"] if parallel else [])
        replica = CanvasReplicaService.load_for_run(agent, owner, owner)
        if surface == "draft":
            assert replica["dsl"] == state
        else:
            assert copy == replica
    assert probe.calls == (["eager"] if parallel else ["stream"])
    assert probe.tools == int(kind == "Agent")
    if stream:
        starts = Counter(e["data"]["component_id"] for e in events if e["event"] == "node_started")
        assert starts == Counter(e["data"]["component_id"] for e in events if e["event"] == "node_finished")
        assert starts[source] == starts[FIRST] == 1
        assert sum(e["event"] == "tool_call" for e in events) == probe.tools
        assert "".join(e["data"]["content"] for e in events if e["event"] == "message") == "A[alpha-beta]"
