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
    created = env["client"].post(url, json={"title": f"{case}-{surface}-{stream}", "dsl": message_graph(kind, case)}, timeout=30).json()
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
@pytest.mark.parametrize("case", ["blocked", "duo-mixed-ab-block", "duo-mixed-ba-block"])
def test_first_delta_over_http(cancel_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kind: str, surface: str, action: str, case: str) -> None:
    env = cancel_api
    probe = Probe(monkeypatch, case)
    before, after = {
        "blocked": ("A[alpha", "-beta]"),
        "duo-mixed-ab-block": ("Calpha-betaAalpha-beta, Balpha", "-two"),
        "duo-mixed-ba-block": ("Aalpha-beta, Balpha", "-twoCalpha-beta"),
    }[case]
    agent, url, payload = setup(env, kind, case, surface, True)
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
        assert "".join(f["data"]["content"] for f in events if f["event"] == "message") == before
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
    assert probe.calls == (["stream"] if case == "blocked" else ["eager", "stream"])
    assert probe.tools == (len(probe.calls) if kind == "Agent" else 0)
    deadline = time.monotonic() + 5
    while True:
        row = stored(env, agent)
        if action == "finish" or row["error"] or time.monotonic() > deadline:
            break
        time.sleep(0.02)
    assert read_state(env, agent) == draft
    if action == "finish":
        assert not row["error"] and row["messages"][-1]["content"] == before + after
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
@pytest.mark.parametrize("case", ["parallel-error", "failure", "duo-fan-ab-both", "duo-fan-ba-source", "duo-mixed-ba-second"])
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
    expected = {
        "parallel-error": (["eager"], [kind + ":source"]),
        "failure": (["stream"], [kind + ":source", FIRST]),
        "duo-fan-ab-both": (["eager", "eager"], [kind + ":source", kind + ":second"]),
        "duo-fan-ba-source": (["eager", "eager"], [kind + ":source"]),
        "duo-mixed-ba-second": (["eager", "stream"], [kind + ":second", FIRST, LAST]),
    }
    calls, failed = expected[case]
    assert probe.calls == calls and probe.tools == (len(calls) if kind == "Agent" else 0)
    assert names.count("error") == 1 and names[-1] == "error"
    assert not {"message_end", "workflow_finished"}.intersection(names) and "[DONE]" not in response.text
    assert "**ERROR**" not in response.text and "controlled failure" not in response.text
    steps = [e["data"] for e in events if e["event"] in ("node_started", "node_finished")]
    assert all("inputs" not in step and "thoughts" not in step for step in steps)
    assert all("inputs" not in item for step in steps for trace in step.get("trace", []) for item in trace["trace"])
    assert [d["component_id"] for d in steps if d.get("error")] == failed
    assert all("args" not in e["data"] for e in events if e["event"] in ("tool_call", "tool_result"))
    row = stored(env, agent)
    assert row["error"] and row["messages"][-1]["role"] == "user" and row["dsl"]["history"] == [["user", "check"]]
    assert replica(env, agent) == original and read_state(env, agent) == draft


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
@pytest.mark.parametrize("layout", ["fan", "mixed", "split", "one"])
@pytest.mark.parametrize("order", ["ab", "ba"])
@pytest.mark.parametrize("fault", ["source", "second", "both", "ok"])
@pytest.mark.parametrize("surface", ["draft", "session"])
@pytest.mark.parametrize("stream", [True, False])
def test_parallel_completion(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kind: str, layout: str, order: str, fault: str, surface: str, stream: bool) -> None:
    """The batch has finished invoking siblings before Canvas visits their outputs."""
    env = release_api
    case = f"duo-{layout}-{order}-{fault}"
    probe = Probe(monkeypatch, case)
    agent, url, payload = setup(env, kind, case, surface, stream)
    draft, original = read_state(env, agent), replica(env, agent)
    response = env["client"].post(url, json=payload, timeout=30)
    assert response.status_code == 200
    row = stored(env, agent)
    state = row["dsl"]
    assert read_state(env, agent) == draft
    assert "**ERROR**" not in response.text and "controlled failure" not in response.text
    source, second = kind + ":source", kind + ":second"
    models = [source, second] if order == "ab" else [second, source]
    # In a single template the placeholder order wins. Independent templates
    # open their producers in message order. Never invoke a skipped stream.
    invoked = [source, second] if layout != "split" else models
    failed = {node for node in models if fault == "both" or node == f"{kind}:{fault}"}
    if layout != "fan" and invoked[0] in failed:
        invoked = invoked[:1]
    assert sorted(probe.producers) == sorted(invoked)
    assert probe.tools == (len(invoked) if kind == "Agent" else 0)
    eager = {"fan": 2, "mixed": 1, "split": 0, "one": 0}[layout]
    assert probe.calls == ["eager"] * eager + ["stream"] * (len(invoked) - eager)
    assert probe.close_count == len(invoked) - eager
    blocked = bool(failed) and (layout == "fan" or (layout == "mixed" and source in failed))
    messages = [] if blocked else [FIRST] if layout == "one" else [FIRST, LAST]
    assert state["path"][:3] == ["begin", *models] and sorted(state["path"][3:]) == sorted(messages)
    for node in models:
        outputs = state["components"][node]["obj"]["params"]["outputs"]
        error = outputs.get("_ERROR", {}).get("value")
        content = outputs.get("content", {}).get("value")
        if node not in invoked:
            assert error == "Stream was not consumed." and not content
        elif node in failed:
            assert error == ("Model execution failed." if layout == "fan" or (layout == "mixed" and node == source) else "Model stream failed.")
            assert not content
        else:
            assert not error and content == ("alpha-beta" if node == source else "alpha-two")

    if failed and messages:
        failed_template = LAST if layout == "split" and invoked[-1] == second else FIRST
        templates = state["path"][3:]
        for node in templates:
            outputs = state["components"][node]["obj"]["params"]["outputs"]
            error = outputs.get("_ERROR", {}).get("value")
            if node == failed_template:
                assert error == "Model stream failed."
            elif templates.index(node) < templates.index(failed_template):
                assert not error and outputs["content"]["value"]
            else:
                assert error == "Stream was not consumed."

    events = sse_events(response.text) if stream else []
    names = [e["event"] for e in events]
    if stream:
        for label in ("node_started", "node_finished"):
            assert sorted(e["data"]["component_id"] for e in events if e["event"] == label) == sorted(state["path"])
        for event in events:
            if event["event"] == "node_finished":
                data = event["data"]
                stored_outputs = state["components"][data["component_id"]]["obj"]["params"]["outputs"]
                assert data["error"] == stored_outputs.get("_ERROR", {}).get("value")
                if data["component_id"] in messages:
                    assert bool(data["error"]) == (not bool(data["outputs"].get("content")))
        assert names.count("tool_call") == names.count("tool_result") == probe.tools
    if failed:
        assert row["error"] and row["messages"][-1]["role"] == "user" and replica(env, agent) == original
        assert state["history"] == [["user", "check"]] and state["globals"]["sys.history"] == ["user: check"]
        if stream:
            assert names.count("error") == 1 and names[-1] == "error" and "[DONE]" not in response.text
            assert not {"workflow_finished", "message_end"}.intersection(names)
            if blocked:
                assert "message" not in names
        else:
            assert response.json()["retcode"] != 0 and not response.json().get("data")
        return

    expected = {FIRST: "A[alpha-beta]" if layout == "split" else "Aalpha-beta, Balpha-two", LAST: {"fan": "Calpha-betaDalpha-two", "mixed": "Calpha-beta", "split": "Dalpha-two", "one": ""}[layout]}
    text = "".join(expected[node] for node in state["path"][3:])
    assert not row["error"] and row["messages"][-1]["content"] == text
    assert state["history"][-1][1]["content"] == expected[state["path"][-1]]
    if stream:
        assert names.count("workflow_finished") == response.text.count("[DONE]") == 1 and "error" not in names
        assert "".join(e["data"]["content"] for e in events if e["event"] == "message") == text
    else:
        assert response.json()["retcode"] == 0 and response.json()["data"]["data"]["content"] == text
    assert replica(env, agent)["dsl"] == state if surface == "draft" else replica(env, agent) == original


@pytest.mark.parametrize("kind", ["Agent", "LLM"])
@pytest.mark.parametrize(
    "layout",
    ["leaf", "business", "duo-fan-ab-source", "duo-fan-ba-source", "duo-fan-ab-both", "duo-fan-ba-both", "goto", "goto-ref", "goto-copy", "leaf-raise", "goto-raise", "early-cancel", "leaf-empty"],
)
@pytest.mark.parametrize("surface", ["draft", "session", "reader"])
@pytest.mark.parametrize("stream", [True, False])
def test_eager_model_error_projection(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kind: str, layout: str, surface: str, stream: bool) -> None:
    from agent.component.llm import LLM
    from tests.support.deferred_message import eager_failure_graph

    env = release_api
    client, url = env["client"], env["base"] + "/api/v1/agents"
    handled = layout.startswith("goto")
    recovery = "recovered" if layout == "goto" else "recovered:Model execution failed."
    dsl = eager_failure_graph(kind, layout)
    case = layout if layout.startswith("duo-") else "eager-raise" if layout.endswith("-raise") else "failure"
    probe = Probe(monkeypatch, case)
    cancel = layout == "early-cancel"
    if cancel:
        # Cancel after the scheduler admitted the batch, before any model or tool starts.
        monkeypatch.setattr(LLM, "is_canceled", lambda self: True)
    public = "Task has been canceled" if cancel else "Model execution failed."
    if layout == "leaf-empty":
        public = "The user message is empty after prompt fitting. Check the model context limit."
    models = dsl["components"]["begin"]["downstream"]
    created = client.post(url, json={"title": "Private diagnostics", "dsl": dsl}, timeout=30).json()
    assert created["retcode"] == 0
    agent = created["data"]["id"]
    req: dict[str, Any] = {"agent_id": agent, "query": "check", "stream": stream, "return_trace": True}
    headers = {}
    if surface == "session":
        req["session_id"] = client.post(f"{url}/{agent}/sessions", json={}, timeout=30).json()["data"]["id"]
    elif surface == "reader":
        update(env, agent, {"release": True, "permission": "team"})
        join_member(env, monkeypatch, 1, UserTenantRole.NORMAL)
        headers = {"Authorization": f"Bearer {env['jwts'][1]}"}
        req["release"] = True
    saved, original = read_state(env, agent), replica(env, agent)
    response = client.post(url + "/chat/completions", headers=headers, json=req, timeout=30)
    assert response.status_code == 200
    row = stored(env, agent)
    assert read_state(env, agent) == saved
    count = 0 if cancel or layout == "leaf-empty" else len(models)
    assert probe.calls == ["eager"] * count and probe.tools == (count if kind == "Agent" else 0)
    for text in (response.text, json.dumps(row), json.dumps(replica(env, agent))):
        assert "controlled failure" not in text and "**ERROR**" not in text
    failed = [node for node in models if node.endswith(":source") or layout.endswith("-both")]
    for node in failed:
        outputs = row["dsl"]["components"][node]["obj"]["params"]["outputs"]
        assert outputs["_ERROR"]["value"] == public
        if cancel and kind == "Agent":
            assert not outputs.get("_created_time", {}).get("value")
    if handled:
        assert not row["error"] and row["messages"][-1]["content"] == recovery
        assert row["dsl"]["history"][-1][1]["content"] == recovery
        if layout == "goto-copy":
            assert row["dsl"]["globals"]["env.copy"] == "Model execution failed."
    else:
        assert row["error"] == public and row["messages"][-1]["role"] == "user"
        assert row["dsl"]["history"] == [["user", "check"]] and replica(env, agent) == original
    if stream:
        frames = sse_events(response.text)
        names = [e["event"] for e in frames]
        started = [e["data"]["component_id"] for e in frames if e["event"] == "node_started"]
        finished = [e["data"] for e in frames if e["event"] == "node_finished"]
        assert started == ["begin", *models, *([COPY] if layout == "goto-copy" else []), *([LAST] if handled else [])]
        assert [entry["component_id"] for entry in finished] == started
        assert [entry["component_id"] for entry in finished if entry.get("error")] == failed
        assert all(entry["error"] == public and entry["elapsed_time"] >= 0 for entry in finished if entry.get("error"))
        assert names.count("error") == int(not handled)
        assert names.count("message_end") == names.count("workflow_finished") == response.text.count("[DONE]") == int(handled)
        if surface == "reader":
            assert all("inputs" not in entry and "thoughts" not in entry for entry in finished)
    else:
        result = response.json()
        if handled:
            assert result["retcode"] == 0 and result["data"]["data"]["content"] == recovery
        else:
            assert result["retcode"] == 102 and result["data"] is False
