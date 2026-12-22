"""A failed attempt that already ran a tool must not become a saved form."""

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
import uvicorn  # noqa: F401 -- initialize before legacy Canvas asyncio compatibility
from sqlalchemy.orm import Session

from api.apps.services.canvas_replica_service import CanvasReplicaService
from api.db.db_models import API4Conversation
from tests.support.agent_resume import FORM, workflow
from tests.support.agent_update_release import release_api as release_api
from tests.support.agent_update_release import sse_events
from tests.support.deferred_message import Probe, message_graph

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("history", ["form", "legacy", "ordinary"])
def test_consumed_form_is_not_replayed_after_model_failure(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, stream: bool, history: str) -> None:
    form = history != "ordinary"
    env = release_api
    probe = Probe(monkeypatch, "failure")
    url = env["base"] + "/api/v1/agents"
    client = env["client"]
    agent = client.post(url, json={"title": "Failed attempt", "dsl": workflow() if form else message_graph("Agent", "plain")}, timeout=30).json()["data"]["id"]
    owner = env["owners"][0]
    replica = CanvasReplicaService.load_for_run(agent, owner, owner)

    def new_session() -> str:
        return client.post(f"{url}/{agent}/sessions", json={}, timeout=30).json()["data"]["id"]

    def read(identifier: str) -> tuple[Any, ...]:
        with Session(env["engine"]) as db:
            row = db.get(API4Conversation, identifier)
            assert row is not None
            return row.round, row.message, row.errors, row.reference, json.loads(row.dsl) if isinstance(row.dsl, str) else row.dsl

    def ask(identifier: str, decision: str = "") -> Any:
        data: dict[str, Any] = {"agent_id": agent, "query": decision or "start", "session_id": identifier, "stream": stream}
        if decision:
            data["inputs"] = {"decision": {"type": "line", "value": decision}}
        return client.post(url + "/chat/completions", json=data, timeout=30)

    session = new_session()
    if form:
        ask(session)
        assert read(session)[-1]["path"] == [FORM] and not probe.tools
    ask(session, "one" if form else "")
    failed = read(session)
    assert failed[2] and failed[1][-1]["role"] == "user"
    assert len(probe.calls) == probe.tools == 1
    probe.case = "plain"
    if form:
        assert failed[1][-2]["runtime_pause"] and failed[-1]["globals"]["env.decisions"] == ["one"]
        if history == "legacy":
            # Old transcripts have no assistant pause descriptor. The execution
            # path and started components are still in the saved runtime DSL.
            with Session(env["engine"]) as db:
                row = db.get(API4Conversation, session)
                assert row is not None and row.message
                row.message = [{k: v for k, v in message.items() if k != "runtime_pause"} for message in row.message]
                db.commit()
            failed = read(session)
        for value in ("one", "different", ""):
            retried = ask(session, value)
            assert len(probe.calls) == probe.tools == 1
            assert read(session) == failed
            if stream:
                assert [event["event"] for event in sse_events(retried.text)] == ["error"]
                assert "[DONE]" not in retried.text
            else:
                assert retried.json()["retcode"] != 0
        # A fresh execution still reaches the form and accepts one response.
        session = new_session()
        ask(session)
        assert read(session)[-1]["path"] == [FORM] and probe.tools == 1
    ask(session, "two" if form else "")
    success = read(session)
    assert len(probe.calls) == probe.tools == 2
    assert not success[2] and success[1][-1]["role"] == "assistant"
    assert CanvasReplicaService.load_for_run(agent, owner, owner) == replica


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("failures", [1, 2])
@pytest.mark.parametrize("stale_sibling", [False, True])
def test_recover_until_first_post_form_execution(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, stream: bool, failures: int, stale_sibling: bool) -> None:
    from agent.canvas import Canvas

    env, probe = release_api, Probe(monkeypatch, "failure")
    url, client = env["base"] + "/api/v1/agents", env["client"]
    dsl = workflow()
    sibling = "Message:parallel"
    if stale_sibling:
        dsl["components"]["begin"]["downstream"].append(sibling)
        dsl["components"][sibling] = {"upstream": ["begin"], "downstream": [], "obj": {"component_name": "Message", "params": {"content": ["parallel"], "stream": False}}}
    agent = client.post(url, json={"title": "Repeated attempt", "dsl": dsl}, timeout=30).json()["data"]["id"]
    session = client.post(f"{url}/{agent}/sessions", json={}, timeout=30).json()["data"]["id"]

    def snapshot() -> dict[str, Any]:
        with Session(env["engine"]) as db:
            row = db.get(API4Conversation, session)
            assert row
            return row.to_dict()

    def submit(decision: str = "") -> Any:
        payload: dict[str, Any] = {"agent_id": agent, "session_id": session, "query": decision or "start", "stream": stream}
        if decision:
            payload["inputs"] = {"decision": {"type": "line", "value": decision}}
        return client.post(url + "/chat/completions", json=payload, timeout=30)

    submit()
    assert snapshot()["message"][-1]["runtime_pause"] and not probe.tools
    if stale_sibling:
        # Both components have diagnostics from an earlier visit. Neither
        # executed in this attempted resume. Do not compare process clocks.
        with Session(env["engine"]) as db:
            row = db.get(API4Conversation, session)
            assert row is not None
            state = json.loads(row.dsl) if isinstance(row.dsl, str) else row.dsl
            assert state is not None and state["path"] == [FORM, sibling]
            for node in state["path"]:
                outputs = state["components"][node]["obj"]["params"].setdefault("outputs", {})
                outputs.update(_created_time={"type": "number", "value": 999999999}, _elapsed_time={"type": "number", "value": 1})
            row.dsl = state
            db.commit()
    with monkeypatch.context() as fault:

        async def interrupt_before_dispatch(self: Canvas, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
            raise RuntimeError("Interrupted before dispatch")
            yield {}

        fault.setattr(Canvas, "_run_impl", interrupt_before_dispatch)
        for index in range(failures):
            submit("early")
            interrupted = snapshot()
            assert interrupted["errors"] and interrupted["message"][-1]["role"] == "user" and interrupted["round"] == index + 2
            assert not probe.tools
    submit("valid")
    failed = snapshot()
    assert failed["errors"] and probe.tools == 1
    assert [item["role"] for item in failed["message"][-failures - 1 :]] == ["user"] * (failures + 1)
    probe.case = "plain"
    response = submit("again")
    assert probe.tools == 1 and snapshot() == failed
    if stream:
        assert [x["event"] for x in sse_events(response.text)] == ["error"] and "[DONE]" not in response.text
    else:
        assert response.json()["retcode"] != 0
