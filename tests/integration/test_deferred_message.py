"""Agent and LLM outputs through the real draft and session completion endpoints."""

import json
import socket
import time
from typing import Any

import pytest
import uvicorn  # noqa: F401 -- initialize before legacy loop patching
from requests import Session as HTTPSession
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.apps.services.canvas_replica_service import CanvasReplicaService
from api.db import UserTenantRole
from api.db.db_models import API4Conversation
from tests.support.agent_update_release import join_member, read_state, sse_events, update
from tests.support.agent_update_release import release_api as release_api
from tests.support.deferred_message import COPY, FIRST, LAST, Probe, message_graph
from tests.support.task_cancellation import cancel
from tests.support.task_cancellation import cancel_api as cancel_api


def stored(env: dict[str, Any], agent: str) -> dict[str, Any]:
    with Session(env["engine"]) as db:
        row = db.scalars(select(API4Conversation).where(API4Conversation.dialog_id == agent)).one()
        dsl = json.loads(row.dsl) if isinstance(row.dsl, str) else row.dsl
        return {"dsl": dsl, "error": row.errors, "messages": row.message}


def replica(env: dict[str, Any], agent: str) -> Any:
    return CanvasReplicaService.load_for_run(agent, env["owners"][0], env["owners"][0])


def setup(env: dict[str, Any], kind: str, case: str, surface: str, stream: bool) -> tuple[str, str, dict[str, Any]]:
    url = env["base"] + "/api/v1/agents"
    created = env["client"].post(url, json={"title": case, "dsl": message_graph(kind, case)}, timeout=30).json()
    assert created["retcode"] == 0, created
    agent = created["data"]["id"]
    payload = {"agent_id": agent, "query": "check", "stream": stream}
    if surface == "session":
        payload["session_id"] = env["client"].post(f"{url}/{agent}/sessions", json={}, timeout=30).json()["data"]["id"]
    return agent, url + "/chat/completions", payload


@pytest.mark.parametrize("kind", ["Agent", "LLM"])
@pytest.mark.parametrize("case", ["single", "mixed", "indirect", "via-first", "nonterminal", "unused", "parallel", "repeat", "structured", "failure", "raised", "parallel-error", "goto", "default"])
@pytest.mark.parametrize("surface", ["draft", "session"])
@pytest.mark.parametrize("stream", [True, False])
def test_completion(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kind: str, case: str, surface: str, stream: bool) -> None:
    env = release_api
    p = Probe(monkeypatch, case)
    source = kind + ":source"
    agent, url, payload = setup(env, kind, case, surface, stream)
    saved, original = read_state(env, agent), replica(env, agent)
    response = env["client"].post(url, json=payload, timeout=30)
    assert response.status_code == 200
    row = stored(env, agent)
    state = row["dsl"]
    copy = replica(env, agent)
    events = sse_events(response.text) if stream else []
    names = [e["event"] for e in events]
    text = "".join(e["data"]["content"] for e in events if e["event"] == "message")
    assert read_state(env, agent) == saved
    assert p.calls == (["stream"] if case in ("single", "repeat", "failure", "raised") else ["eager"])
    assert p.tools == int(kind == "Agent")
    assert p.close_count == p.calls.count("stream")
    assert "functools.partial" not in response.text
    if stream and kind == "Agent":
        assert names.count("tool_call") == names.count("tool_result") == 1
        assert events[names.index("tool_call")]["data"]["call_id"] == events[names.index("tool_result")]["data"]["call_id"]
    if case in ("failure", "raised", "parallel-error"):
        assert "**ERROR**" not in response.text and "controlled failure" not in response.text
        assert row["error"] and row["messages"][-1]["role"] == "user"
        assert state["history"] == [["user", "check"]] and state["globals"]["sys.history"] == ["user: check"]
        assert copy == original
        if stream:
            assert names.count("error") == 1 and names[-1] == "error" and "[DONE]" not in response.text
            assert not {"workflow_finished", "message_end"}.intersection(names)
            assert text == ("" if case == "parallel-error" else "A[alpha")
            if case == "parallel-error":
                assert state["path"] == ["begin", source] and row["error"] == "Model execution failed."
                assert [e["data"]["component_id"] for e in events if e["event"] == "node_started"] == ["begin", source]
                assert [e["data"]["component_id"] for e in events if e["event"] == "node_finished" and e["data"]["error"]] == [source]
        else:
            assert response.json()["retcode"] != 0 and not response.json().get("data")
        return
    expected = {
        "parallel": "A[alpha-beta]B[alpha-beta]",
        "mixed": "A[alpha-beta]B[alpha-beta]",
        "indirect": "A[alpha-beta]B[alpha-beta]",
        "via-first": "A[alpha-beta]B[alpha-beta]",
        "nonterminal": "A[alpha-beta]B[alpha-beta]",
        "repeat": "alpha-beta/alpha-beta",
        "unused": "fixed",
        "structured": "number=7",
        "goto": "recovered",
        "default": "A[fallback]",
    }.get(case, "A[alpha-beta]")
    terminal = "B[alpha-beta]" if case in ("parallel", "mixed", "indirect", "via-first", "nonterminal") else expected
    assert not row["error"] and row["messages"][-1]["content"] == expected
    assert state["history"][-1][1]["content"] == terminal
    assert state["globals"]["sys.history"][-1] == f"assistant: {state['history'][-1][1]}"
    if case in ("mixed", "indirect", "via-first", "nonterminal"):
        assert state["globals"]["env.copy"] == "alpha-beta" and state["path"].count(COPY) == 1
    if case == "goto":
        assert FIRST not in state["path"] and LAST in state["path"]
    if stream:
        assert text == expected and names.count("workflow_finished") == response.text.count("[DONE]") == 1
        assert "error" not in names
        assert next(e["data"]["outputs"]["content"] for e in events if e["event"] == "workflow_finished") == terminal
        for name in ("node_started", "node_finished"):
            ids = [e["data"]["component_id"] for e in events if e["event"] == name]
            assert sorted(ids) == sorted(set(state["path"])) and ids.count(source) == 1
    else:
        assert response.json()["retcode"] == 0 and response.json()["data"]["data"]["content"] == expected
    assert copy["dsl"] == state if surface == "draft" else copy == original


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
@pytest.mark.parametrize("surface", ["draft", "session"])
@pytest.mark.parametrize("action", ["finish", "disconnect", "cancel"])
def test_first_delta_over_http(cancel_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kind: str, surface: str, action: str) -> None:
    env = cancel_api
    probe = Probe(monkeypatch, "blocked")
    agent, url, payload = setup(env, kind, "blocked", surface, True)
    original, draft = replica(env, agent), read_state(env, agent)
    events = []
    with HTTPSession() as client, client.post(url, headers=env["client"].headers, json=payload, stream=True, timeout=25) as response:
        assert response.status_code == 200
        lines = response.iter_lines(chunk_size=1)
        for line in lines:
            if line.startswith(b"data:"):
                frame = json.loads(line[5:])
                events.append(frame)
                if frame["event"] == "message" and frame["data"]["content"] == "alpha":
                    break
        assert probe.blocked.wait(3) and not probe.closed.is_set()
        assert "".join(f["data"]["content"] for f in events if f["event"] == "message") == "A[alpha"
        assert not any(f["event"] in ("workflow_finished", "message_end") for f in events)
        assert replica(env, agent) == original
        if action == "disconnect":
            connection = response.raw._connection
            assert connection is not None and connection.sock is not None
            connection.sock.shutdown(socket.SHUT_RDWR)
            response.close()
            lines.close()
        else:
            if action == "cancel":
                assert cancel(env, events[0]["task_id"]).json()["retcode"] == 0
            assert probe.loop
            probe.loop.call_soon_threadsafe(probe.release.set)
            tail = [line for line in lines if line.startswith(b"data:")]
            assert (b"data:[DONE]" in tail) is (action == "finish")
            events.extend(json.loads(line[5:]) for line in tail if line != b"data:[DONE]")
    assert probe.closed.wait(5) and probe.close_count == 1
    assert probe.calls == ["stream"] and probe.tools == int(kind == "Agent")
    deadline = time.monotonic() + 5
    while True:
        row = stored(env, agent)
        if action == "finish" or row["error"] or time.monotonic() > deadline:
            break
        time.sleep(0.02)
    assert read_state(env, agent) == draft
    if action == "finish":
        assert not row["error"] and row["messages"][-1]["content"] == "A[alpha-beta]"
        assert sum(f["event"] == "workflow_finished" for f in events) == 1
    else:
        assert row["error"] and row["messages"][-1]["role"] == "user"
        assert row["dsl"]["history"] == [["user", "check"]] and row["dsl"]["globals"]["sys.history"] == ["user: check"]
        assert replica(env, agent) == original
        assert not any(f["event"] in ("workflow_finished", "message_end") for f in events)
        if action == "cancel":
            assert "cancel" in row["error"].lower() and events[-1]["event"] == "error"


@pytest.mark.parametrize("surface", ["draft", "session"])
@pytest.mark.parametrize("case", ["pair-first", "pair-second", "pair-success"])
def test_two_producers(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, case: str, surface: str) -> None:
    env = release_api
    probe = Probe(monkeypatch, case)
    agent, url, payload = setup(env, "LLM", case, surface, True)
    draft, original = read_state(env, agent), replica(env, agent)
    response = env["client"].post(url, json=payload, timeout=30)
    assert response.status_code == 200
    row = stored(env, agent)
    assert read_state(env, agent) == draft
    events = sse_events(response.text)
    names = [e["event"] for e in events]
    data = [e["data"] for e in events if e["event"] == "node_finished"]
    ids = ["begin", "LLM:source", "LLM:second", FIRST]
    assert probe.producers == ids[1 : 2 if case == "pair-first" else 3]
    assert probe.calls == ["stream"] * len(probe.producers) and probe.close_count == len(probe.calls)
    assert [e["data"]["component_id"] for e in events if e["event"] == "node_started"] == ids
    assert [d["component_id"] for d in data] == ids
    text = "".join(e["data"]["content"] for e in events if e["event"] == "message")
    assert "functools.partial" not in response.text
    if case == "pair-success":
        assert text == "Aalpha-beta, Balpha-beta" == row["messages"][-1]["content"] == row["dsl"]["history"][-1][1]["content"]
        assert not row["error"] and not any(d["error"] for d in data)
        assert names.count("workflow_finished") == response.text.count("[DONE]") == 1
        assert replica(env, agent)["dsl"] == row["dsl"] if surface == "draft" else replica(env, agent) == original
        return
    assert row["error"] and row["messages"][-1]["role"] == "user" and replica(env, agent) == original
    assert row["dsl"]["history"] == [["user", "check"]] and row["dsl"]["globals"]["sys.history"] == ["user: check"]
    assert names.count("error") == 1 and names[-1] == "error" and "[DONE]" not in response.text
    assert not {"workflow_finished", "message_end"}.intersection(names)
    assert text == ("Aalpha" if case == "pair-first" else "Aalpha-beta, Balpha")
    assert [d["component_id"] for d in data if d["error"]] == ids[1 if case == "pair-first" else 2 :]
    assert not data[2]["outputs"].get("content")
    if case == "pair-second":
        assert data[1]["outputs"]["content"] == "alpha-beta"
    else:
        assert "not consumed" in data[2]["error"].lower()


@pytest.mark.parametrize("kind", ["Agent", "LLM"])
@pytest.mark.parametrize("case", ["parallel-error", "failure"])
def test_published_model_failure(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kind: str, case: str) -> None:
    env = release_api
    probe = Probe(monkeypatch, case)
    agent, url, payload = setup(env, kind, case, "draft", True)
    update(env, agent, {"release": True, "permission": "team"})
    join_member(env, monkeypatch, 1, UserTenantRole.NORMAL)
    original, draft = replica(env, agent), read_state(env, agent)
    headers = {"Authorization": f"Bearer {env['jwts'][1]}"}
    response = env["client"].post(url, headers=headers, json={**payload, "release": True, "return_trace": True}, timeout=30)
    assert response.status_code == 200
    events = sse_events(response.text)
    names = [e["event"] for e in events]
    assert probe.calls == (["eager"] if case == "parallel-error" else ["stream"]) and probe.tools == int(kind == "Agent")
    assert names.count("error") == 1 and names[-1] == "error"
    assert not {"message_end", "workflow_finished"}.intersection(names) and "[DONE]" not in response.text
    assert "**ERROR**" not in response.text and "controlled failure" not in response.text
    steps = [e["data"] for e in events if e["event"] in ("node_started", "node_finished")]
    assert all("inputs" not in step and "thoughts" not in step for step in steps)
    assert all("inputs" not in item for step in steps for trace in step.get("trace", []) for item in trace["trace"])
    assert [d["component_id"] for d in steps if d.get("error")] == [kind + ":source"] + ([FIRST] if case == "failure" else [])
    assert all("args" not in e["data"] for e in events if e["event"] in ("tool_call", "tool_result"))
    row = stored(env, agent)
    assert row["error"] and row["messages"][-1]["role"] == "user" and row["dsl"]["history"] == [["user", "check"]]
    assert replica(env, agent) == original and read_state(env, agent) == draft
