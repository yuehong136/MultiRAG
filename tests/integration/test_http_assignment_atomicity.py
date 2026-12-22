"""Read back assignment failures and independent sibling changes over the real API."""

import json
from typing import Any

import pytest
import uvicorn  # noqa: F401 -- initialize before legacy loop patching
from sqlalchemy import select
from sqlalchemy.orm import Session

from agent.component.variable_assigner import VariableAssigner
from api.apps.services.canvas_replica_service import CanvasReplicaService
from api.db.db_models import API4Conversation
from tests.support.agent_update_release import read_state, sse_events
from tests.support.agent_update_release import release_api as release_api
from tests.support.canvas_path_reset import dag_dsl

SEED = "VariableAssigner:seed"
LEFT = "VariableAssigner:left"
RIGHT = "VariableAssigner:right"
DONE = "Message:done"
RECOVER = "Message:recover"


def assignment_graph(case: str, reverse: bool) -> dict[str, Any]:
    targets = [RIGHT, LEFT] if reverse else [LEFT, RIGHT]
    edges = {"begin": [SEED], SEED: targets, LEFT: [DONE], RIGHT: [DONE], DONE: []}
    if case == "recover":
        edges[RIGHT] = []
        edges[RECOVER] = []
    if case == "message":
        edges[SEED] = [DONE, LEFT] if reverse else [LEFT, DONE]
        edges[LEFT] = []
        edges[RIGHT] = []
    dsl = dag_dsl(edges)
    payload = {"nested": {"items": [1], "n": 0}}
    if case in ("empty", "nonempty"):
        payload["nested"]["box"] = {} if case == "empty" else {"seed": 1}
    dsl["globals"].update({"env.source": payload, "env.n": 7})
    dsl["variables"].update({"source": {"type": "object", "value": payload}, "n": {"type": "number", "value": 7}})

    def fields(node: str) -> dict[str, Any]:
        return dsl["components"][node]["obj"]["params"]

    fields(SEED)["variables"] = [
        {"variable": "begin@payload", "operator": "overwrite", "parameter": "env.source"},
        {"variable": "begin@alias", "operator": "overwrite", "parameter": "begin@payload.nested"},
    ]
    fields(LEFT)["variables"] += [
        {"variable": "begin@payload.nested.items", "operator": "append", "parameter": "env.n"},
        {"variable": "begin@alias.left", "operator": "overwrite", "parameter": "env.n"},
    ]
    fields(RIGHT)["variables"] += [
        {"variable": "begin@payload.nested.right", "operator": "overwrite", "parameter": "env.n"},
    ]
    if case in ("empty", "nonempty"):
        fields(SEED)["variables"].append({"variable": "begin@blank", "operator": "overwrite", "parameter": "begin@alias.box"})
        fields(LEFT)["variables"].append({"variable": "begin@blank.a", "operator": "overwrite", "parameter": "env.n"})
        fields(RIGHT)["variables"].append({"variable": "begin@payload.nested.box.b", "operator": "overwrite", "parameter": "env.n"})
    if case in ("fail", "recover"):
        fields(LEFT)["variables"].append({})
    if case == "recover":
        fields(LEFT).update(exception_method="goto", exception_goto=[RECOVER])
        fields(RECOVER)["content"] = ["recover={env.left}/{env.right}/{begin@alias.items}"]
    if case == "conflict":
        fields(RIGHT)["variables"].append({"variable": "{{begin@payload.nested.left}}", "operator": "overwrite", "parameter": "env.n"})
    if case == "read":
        fields(RIGHT)["variables"].append({"variable": "env.right", "operator": "overwrite", "parameter": "begin@alias.items.0"})
    fields(DONE)["content"] = ["done={env.left}"] if case == "message" else ["done={env.left}/{env.right}/{begin@alias.items}"]
    return dsl


@pytest.mark.parametrize("case", ["fail", "recover", "conflict", "read", "success", "message", "empty", "nonempty"])
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("surface", ["draft", "session"])
@pytest.mark.parametrize("stream", [True, False])
def test_http_assignment_result(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, case: str, reverse: bool, surface: str, stream: bool) -> None:
    env = release_api
    client = env["client"]
    url = env["base"] + "/api/v1/agents"
    dsl = assignment_graph(case, reverse)
    created = client.post(url, json={"title": case, "dsl": dsl}, timeout=30).json()
    assert created["retcode"] == 0, created
    agent = created["data"]["id"]
    request: dict[str, Any] = {"agent_id": agent, "stream": stream, "query": "check"}
    if surface == "session":
        session = client.post(f"{url}/{agent}/sessions", json={}, timeout=30).json()
        assert session["retcode"] == 0
        request["session_id"] = session["data"]["id"]

    def replica() -> Any:
        return CanvasReplicaService.load_for_run(agent, env["owners"][0], env["owners"][0])

    original = read_state(env, agent)
    previous = replica()
    invoke = VariableAssigner._invoke
    calls = []

    def track(self: VariableAssigner, **kwargs: Any) -> None:
        calls.append(self._id)
        invoke(self, **kwargs)

    monkeypatch.setattr(VariableAssigner, "_invoke", track)
    response = client.post(url + "/chat/completions", json=request, timeout=30)
    assert response.status_code == 200
    assert read_state(env, agent) == original
    with Session(env["engine"]) as db:
        record = db.scalars(select(API4Conversation).where(API4Conversation.dialog_id == agent)).one()
        saved = json.loads(record.dsl) if isinstance(record.dsl, str) else record.dsl
        error, messages = record.errors, record.message
    assert saved is not None and messages
    events = sse_events(response.text) if stream else []
    names = [e["event"] for e in events]
    success = case in ("success", "nonempty")
    good = success or case == "recover"
    conflict = case in ("conflict", "read", "message", "empty")
    assert sorted(calls) == sorted([SEED] if conflict else [SEED, LEFT, RIGHT])
    data = saved["globals"]
    assert data["env.left"] == int(success) and data["env.right"] == int(not conflict)
    expected: dict[str, Any] = {"n": 0, "items": [1]}
    if not conflict:
        expected.update(right=7)
    if success:
        expected.update(left=7, items=[1, 7])
    outputs = saved["components"]["begin"]["obj"]["params"]["outputs"]
    if case in ("empty", "nonempty"):
        expected["box"] = {} if case == "empty" else {"seed": 1, "a": 7, "b": 7}
        assert outputs["blank"]["value"] == expected["box"]
    assert outputs["alias"]["value"] == outputs["payload"]["value"]["nested"] == data["env.source"]["nested"] == expected
    assert bool(error) is not good
    if stream:
        starts = [e["data"]["component_id"] for e in events if e["event"] == "node_started"]
        finished = [e["data"] for e in events if e["event"] == "node_finished"]
        assert sorted(starts) == sorted(entry["component_id"] for entry in finished) and len(starts) == len(set(starts))
        failed = [entry["component_id"] for entry in finished if entry.get("error")]
        assert failed == ([LEFT] if case in ("fail", "recover") else [])
        if conflict:
            assert starts == ["begin", SEED] and saved["path"] == starts
        if case == "recover":
            assert RECOVER in starts and DONE not in starts
        assert names.count("workflow_finished") == int(good) and names.count("error") == int(not good)
        assert names.count("message_end") == response.text.count("[DONE]") == int(good)
    else:
        payload = response.json()
        if good:
            assert payload["retcode"] == 0 and payload["data"]["event"] == ("message_end" if surface == "session" else "workflow_finished")
            assert payload["data"]["data"]["content"] == messages[-1]["content"]
        else:
            assert payload["retcode"] == 102 and payload["data"] is False
    if good:
        answer = "done=1/1/[1, 7]" if success else "recover=0/1/[1]"
        assert messages[-1]["role"] == "assistant" and messages[-1]["content"] == answer
        assert data["sys.history"][-1].startswith("assistant: ") and answer in data["sys.history"][-1]
        assert saved["history"][-1][1]["content"] == messages[-1]["content"]
        if surface == "draft":
            assert replica()["dsl"] == saved
            return
    else:
        assert messages[-1]["role"] == "user" and "message" not in names
        assert saved["history"] == [["user", "check"]] and saved["globals"]["sys.history"] == ["user: check"]
    assert replica() == previous
