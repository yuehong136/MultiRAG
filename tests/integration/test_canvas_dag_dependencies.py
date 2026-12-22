"""Real HTTP, Canvas, SQL and replica checks for ordinary batch admission."""

import json
from typing import Any

import pytest
import uvicorn  # noqa: F401 -- initialize before Canvas asyncio compatibility
from sqlalchemy import select
from sqlalchemy.orm import Session

from agent.component.variable_assigner import VariableAssigner
from api.apps.services.canvas_replica_service import CanvasReplicaService
from api.db.db_models import API4Conversation
from tests.support.agent_update_release import read_state, sse_events, update
from tests.support.agent_update_release import release_api as release_api
from tests.support.canvas_path_reset import dag_dsl, nested_assignment_dsl

COPY = "VariableAssigner:copy"
DRAFT = "Message:draft"
GOOD = "VariableAssigner:good"
BAD = "Message:bad"
ANSWER = "Message:answer"
PREVIEW = "inactive-preview"


def dependency_dsl(case: str) -> dict[str, Any]:
    edges = {"begin": [COPY], COPY: [ANSWER], DRAFT: [], ANSWER: []}
    if case in {"good-first", "bad-first"}:
        edges = {"begin": [GOOD, BAD] if case == "good-first" else [BAD, GOOD], GOOD: [], BAD: [], DRAFT: []}
    elif case in {"sibling-first", "copy-first"}:
        edges["begin"] = [DRAFT, COPY] if case == "sibling-first" else [COPY, DRAFT]
    elif case == "upstream":
        edges["begin"], edges[DRAFT] = [DRAFT], [COPY]
    elif case == "terminal":
        edges[COPY] = []
        del edges[ANSWER]
    dsl = dag_dsl(edges)
    nodes = dsl["components"]
    nodes[DRAFT]["obj"]["params"].update(content=["ready"], outputs={"content": {"type": "str", "value": None if case == "unset" else PREVIEW}})
    if BAD in nodes:
        nodes[BAD]["obj"]["params"]["content"] = ["{Message:draft@content}"]
        return dsl

    array = case in {"append", "extend"}
    initial = [] if array else "initial"
    dsl["globals"]["env.dest"] = initial
    dsl["variables"]["dest"] = {"type": "array" if array else "string", "value": initial}
    fields = nodes[COPY]["obj"]["params"]
    source = f"{DRAFT}@content"
    item = {"variable": "env.dest", "operator": "overwrite", "parameter": source}
    if case == "target":
        item.update(variable="{{Message:draft@payload.nested.value}}", operator="set", parameter="changed")
    elif array:
        item.update(operator=case, parameter="{Message:draft@payload.nested.items}")
    elif case == "literal":
        item.update(operator="set", parameter=source)
    elif case == "template":
        item.update(operator="set", parameter="copy {Message:draft@content}")
    fields["variables"] = [item]
    if case == "late":
        fields["variables"].insert(0, {"variable": "env.dest", "operator": "set", "parameter": "partial"})
    if ANSWER in nodes:
        nodes[ANSWER]["obj"]["params"]["content"] = ["dest={env.dest}"]
    return dsl


NESTED_REJECTED = ("clear", "overwrite", "set", "empty", "append", "drop-head", "drop-tail", "remove-first", "remove-last", "dynamic")
NESTED_LITERAL = ("shared", "extend", "index", "json", "none", "increment", "known-null", "list", "literal-json")


@pytest.mark.parametrize(
    "case",
    [
        *(f"nested-{change}" for change in (*NESTED_REJECTED, *NESTED_LITERAL)),
        "terminal",
        "preview",
        "unset",
        "append",
        "extend",
        "late",
        "target",
        "template",
        "good-first",
        "bad-first",
        "sibling-first",
        "copy-first",
        "upstream",
        "literal",
    ],
)
@pytest.mark.parametrize("surface", ["draft", "session"])
@pytest.mark.parametrize("stream", [True, False])
def test_http_batch_dependencies(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, case: str, surface: str, stream: bool) -> None:
    env = release_api
    url = f"{env['base']}/api/v1/agents"
    nested = case.startswith("nested-")
    dsl = nested_assignment_dsl(case.removeprefix("nested-")) if nested else dependency_dsl(case)
    created = env["client"].post(url, json={"title": case, "dsl": dsl}, timeout=30)
    assert created.status_code == 200 and created.json()["retcode"] == 0, created.text
    agent_id = created.json()["data"]["id"]
    request: dict[str, Any] = {"agent_id": agent_id, "query": "test", "stream": stream}
    if surface == "session":
        session = env["client"].post(f"{url}/{agent_id}/sessions", json={}, timeout=30)
        assert session.status_code == 200 and session.json()["retcode"] == 0, session.text
        request["session_id"] = session.json()["data"]["id"]

    def replica() -> Any:
        return CanvasReplicaService.load_for_run(agent_id, env["owners"][0], env["owners"][0])

    before, replica_before = read_state(env, agent_id), replica()
    calls: list[str] = []
    invoke = VariableAssigner._invoke

    def track(self: VariableAssigner, **kwargs: Any) -> None:
        calls.append(self._id)
        invoke(self, **kwargs)

    monkeypatch.setattr(VariableAssigner, "_invoke", track)
    response = env["client"].post(f"{url}/chat/completions", json=request, timeout=30)
    assert response.status_code == 200 and PREVIEW not in response.text
    assert read_state(env, agent_id) == before
    with Session(env["engine"]) as db:
        record = db.scalars(select(API4Conversation).where(API4Conversation.dialog_id == agent_id)).one()
        assert record.message
        stored = json.loads(record.dsl) if isinstance(record.dsl, str) else record.dsl
        assert stored is not None
        messages, error = record.message, record.errors
    events = sse_events(response.text) if stream else []
    names = [event.get("event") for event in events]
    started = [event["data"]["component_id"] for event in events if event.get("event") == "node_started"]
    finished = [event["data"]["component_id"] for event in events if event.get("event") == "node_finished"]
    if case in {"literal", "upstream"} or (nested and case.removeprefix("nested-") in NESTED_LITERAL):
        value = "ready" if case == "upstream" else f"{DRAFT}@content"
        if nested:
            value = "copy:{Message:draft@content}"
        answer = ("ready" if case == "upstream" else "") + "dest=" + value
        assert calls == (["VariableAssigner:a", "VariableAssigner:b"] if nested else [COPY]) and not error
        assert stored["globals"]["env.dest"] == value
        assert stored["history"][-1][1]["content"] == "dest=" + value
        assert messages[-1]["role"] == "assistant" and messages[-1]["content"] == answer
        if stream:
            assert started == finished == stored["path"] and len(started) == len(set(started))
            assert names.count("workflow_finished") == 1 and "error" not in names and response.text.count("[DONE]") == 1
            assert "".join(event["data"]["content"] for event in events if event.get("event") == "message") == answer
        else:
            assert response.json()["retcode"] == 0 and response.json()["data"]["data"]["content"] == answer
        if surface == "draft":
            assert replica()["dsl"] == stored
        else:
            assert replica() == replica_before
        return

    expected_calls = ["VariableAssigner:a"] if nested else []
    expected_path = ["begin", *expected_calls]
    if stream:
        assert events[-1]["message"] == "Workflow input dependency has not completed"
        assert events[-1]["code"] == (500 if surface == "draft" else 100)
        assert started == finished == expected_path
        assert names[-1] == "error" and names.count("error") == 1 and "[DONE]" not in response.text
        assert not {"message", "workflow_finished", "message_end"}.intersection(names)
    else:
        assert response.json()["retcode"] != 0 and not response.json().get("data")
    assert stored["path"] == expected_path
    assert calls == expected_calls and error and "dependency" in error.lower()
    assert messages[-1]["role"] == "user" and messages[-1]["content"] == "test"
    assert not any(role == "assistant" for role, _ in stored["history"])
    assert not any(item.startswith("assistant:") for item in stored["globals"]["sys.history"])
    assert all(stored["globals"][key] == value for key, value in dsl["globals"].items() if key.startswith("env."))
    assert replica() == replica_before


@pytest.mark.parametrize("stream", [True, False])
def test_rejected_snapshot_stays_pinned_and_new_session_uses_fixed_draft(release_api: dict[str, Any], stream: bool) -> None:
    env = release_api
    url = f"{env['base']}/api/v1/agents"
    created = env["client"].post(url, json={"title": "snapshot", "dsl": dependency_dsl("preview")}, timeout=30)
    assert created.status_code == 200 and created.json()["retcode"] == 0
    agent = created.json()["data"]["id"]
    update(env, agent, {"release": True})

    def session(published: bool) -> str:
        response = env["client"].post(f"{url}/{agent}/sessions", json={"release": published}, timeout=30)
        assert response.status_code == 200 and response.json()["retcode"] == 0
        return response.json()["data"]["id"]

    def run(sid: str, *, valid: bool) -> None:
        payload = {"session_id": sid, "agent_id": agent, "query": "check", "stream": stream}
        response = env["client"].post(f"{url}/chat/completions", json=payload, timeout=30)
        assert response.status_code == 200 and PREVIEW not in response.text
        if stream:
            events = sse_events(response.text)
            assert events[-1]["session_id"] == sid
            assert [event["event"] for event in events].count("workflow_finished") == int(valid)
            assert response.text.count("[DONE]") == int(valid)
            if valid:
                assert "".join(event["data"]["content"] for event in events if event["event"] == "message") == "dest=fixed"
            else:
                assert events[-1]["event"] == "error"
                assert not any(event["event"] in {"message", "message_end"} for event in events)
        else:
            assert (response.json()["retcode"] == 0) is valid
            if valid:
                assert response.json()["data"]["data"]["content"] == "dest=fixed"

    original = session(False)
    run(original, valid=False)
    fixed = dependency_dsl("literal")
    fixed["components"][COPY]["obj"]["params"]["variables"][0]["parameter"] = "fixed"
    update(env, agent, {"dsl": fixed})
    before = read_state(env, agent)
    run(original, valid=False)
    published = session(True)
    run(published, valid=False)
    retry = session(False)
    run(retry, valid=True)
    assert read_state(env, agent) == before
    owner = env["owners"][0]
    assert CanvasReplicaService.load_for_run(agent, owner, owner)["dsl"] == before["dsl"]
    with Session(env["engine"]) as db:
        for sid in (original, published, retry):
            record = db.get(API4Conversation, sid)
            assert record is not None
            stored = json.loads(record.dsl) if isinstance(record.dsl, str) else record.dsl
            if sid == retry:
                assert not record.errors and record.message[-1]["content"] == stored["history"][-1][1]["content"] == "dest=fixed"
                assert stored["globals"]["env.dest"] == "fixed"
            else:
                assert "dependency" in record.errors.lower()
                assert record.message[-1]["role"] == "user"
                assert stored["history"] == [["user", "check"]] * (2 if sid == original else 1)
                assert stored["globals"]["env.dest"] == "initial"
                assert stored["components"][COPY]["obj"]["params"]["variables"][0]["operator"] == "overwrite"
