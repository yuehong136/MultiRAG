"""Beta auth, registered HTTP, real Canvas/SQL/Redis and controlled node output."""

import copy
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
import uvicorn  # noqa: F401 -- initialize before legacy Canvas asyncio compatibility
from sqlalchemy.orm import Session

from agent.canvas import Canvas
from agent.component.message import Message
from api.db.db_models import API4Conversation, APIToken, Tenant, User, UserCanvas, UserCanvasVersion, UserTenant
from api.db.services.api_service import API4ConversationService
from core.utils.redis_conn import REDIS_CONN
from tests.support.agent_update_release import message_dsl, read_state, sse_events, update
from tests.support.agent_update_release import release_api as release_api


@pytest.fixture(scope="module", autouse=True)
def resource_ledger(bootstrapped_engine: sa.Engine, request: pytest.FixtureRequest) -> Iterator[list[dict[str, Any]]]:
    cases: list[dict[str, Any]] = []
    yield cases
    owners = [owner for case in cases for owner in case["owners"]]
    with Session(bootstrapped_engine) as db:
        remaining = {
            model.__name__: db.scalar(sa.select(sa.func.count()).select_from(model).where(column.in_(owners)))
            for model, column in [(UserCanvas, UserCanvas.user_id), (Tenant, Tenant.id), (User, User.id), (UserTenant, UserTenant.user_id), (APIToken, APIToken.tenant_id)]
        }
    residual_keys = [key.decode() for case in cases for identifier in [*case["owners"], *case["task_ids"], *case["agent_ids"]] for key in REDIS_CONN.REDIS.scan_iter(match=f"*{identifier}*")]
    result = {"database": bootstrapped_engine.url.database, "cases": cases, "remaining_rows": remaining, "remaining_redis_keys": residual_keys}
    if directory := request.config.getoption("--test-report-dir"):
        (Path(directory) / "agentbot-resources.json").write_text(json.dumps(result, indent=2) + "\n")
    assert not any(remaining.values()) and not residual_keys


def _agent(env: dict[str, Any], ledger: list[dict[str, Any]], dsl: dict[str, Any] | None = None) -> tuple[str, dict[str, str]]:
    response = env["client"].post(f"{env['base']}/api/v1/agents", json={"title": "Beta structured output", "dsl": dsl or message_dsl("published answer")}, timeout=30)
    assert response.status_code == 200 and response.json()["retcode"] == 0, response.text
    agent_id = response.json()["data"]["id"]
    beta = uuid4().hex
    with Session(env["engine"]) as db:
        token = db.scalar(sa.select(APIToken).where(APIToken.token == env["keys"][0]))
        token.beta = beta
        db.commit()
    ledger.append({"owners": env["owners"], "agent_ids": [agent_id], "task_ids": env["task_ids"], "listener": env["base"]})
    return agent_id, {"Authorization": f"Bearer {beta}"}


def _stored(env: dict[str, Any], agent_id: str) -> dict[str, Any]:
    with Session(env["engine"]) as db:
        rows = list(db.scalars(sa.select(API4Conversation).where(API4Conversation.dialog_id == agent_id)))
        assert len(rows) == 1
        return copy.deepcopy(rows[0].to_dict())


@pytest.mark.parametrize("stream", [False, True])
def test_beta_http_structured_results_match_canvas_and_committed_session(release_api: dict[str, Any], resource_ledger: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, stream: bool) -> None:
    env = release_api
    agent_id, headers = _agent(env, resource_ledger)
    update(env, agent_id, {"dsl": message_dsl("published answer"), "release": True})
    update(env, agent_id, {"dsl": message_dsl("new draft")})
    before = read_state(env, agent_id)
    reference = {"chunks": {"0": {"chunk_id": "controlled-source", "content_with_weight": "controlled reference"}}, "doc_aggs": [{"doc_id": "controlled-doc"}]}
    original_invoke, original_run = Message._invoke_async, Canvas.run
    closed: list[str] = []

    async def node_output(self: Message, **kwargs: Any) -> None:
        await original_invoke(self, **kwargs)
        self.set_output("structured", {"count": 2, "approved": False})
        self._canvas.retrieval.append(copy.deepcopy(reference))

    async def track_close(self: Canvas, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        try:
            async with aclosing(original_run(self, **kwargs)) as events:
                async for event in events:
                    yield event
        finally:
            closed.append(self.task_id)

    monkeypatch.setattr(Message, "_invoke_async", node_output)
    monkeypatch.setattr(Canvas, "run", track_close)
    response = env["client"].post(
        f"{env['base']}/api/v1/agentbots/{agent_id}/completions?release=true", headers=headers, json={"query": "beta question", "stream": stream, "return_trace": True}, timeout=30
    )
    assert response.status_code == 200, response.text
    if stream:
        events = sse_events(response.text)
        assert response.text.endswith("data:[DONE]\n\n") and response.text.count("[DONE]") == 1
        assert not any(event.get("event") == "error" for event in events)
        assert {"workflow_started", "node_started", "node_finished", "message_end", "workflow_finished"} <= {event["event"] for event in events}
        for event in events:
            assert event["session_id"] and event["message_id"] and event["task_id"]
            assert "inputs" not in event["data"] and "thoughts" not in event["data"]
            assert set(event["data"].get("outputs", {})) <= {"structured"}
        assert "".join(event["data"]["content"] for event in events if event.get("event") == "message") == "published answer"
        assert next(event for event in events if event.get("event") == "node_finished" and event["data"]["component_id"] == "Message:answer")["data"]["outputs"]["structured"] == {
            "count": 2,
            "approved": False,
        }
    else:
        assert response.json()["code"] == 0, response.text
        data = response.json()["data"]["data"]
        assert data["content"] == "published answer" and data["reference"] == reference
        assert data["structured"] == {"Message:answer": {"count": 2, "approved": False}}
        assert len(data["trace"]) == 2
    stored = _stored(env, agent_id)
    assert stored["message"][-1]["content"] == "published answer" and stored["round"] == 1 and not stored["errors"]
    assert stored["reference"][-1] == reference
    restored = Canvas(stored["dsl"])
    try:
        assert restored.get_component_obj("Message:answer").output("structured") == {"count": 2, "approved": False}
    finally:
        restored._thread_pool.shutdown(wait=True)
    assert closed == env["task_ids"][:1] and read_state(env, agent_id) == before


def test_beta_http_pause_form_survives_and_resumes_same_canvas(release_api: dict[str, Any], resource_ledger: list[dict[str, Any]]) -> None:
    env = release_api
    dsl = message_dsl("form complete")
    dsl["components"]["begin"]["downstream"] = ["UserFillUp:form"]
    dsl["components"]["Message:answer"]["upstream"] = ["UserFillUp:form"]
    dsl["components"]["UserFillUp:form"] = {
        "obj": {"component_name": "UserFillUp", "params": {"inputs": {"approval": {"type": "line", "name": "Approval", "value": None}}, "tips": "Approve"}},
        "upstream": ["begin"],
        "downstream": ["Message:answer"],
    }
    agent_id, headers = _agent(env, resource_ledger, dsl)
    url = f"{env['base']}/api/v1/agentbots/{agent_id}/completions"
    first = env["client"].post(url, headers=headers, json={"query": "start", "stream": False}, timeout=30)
    assert first.json()["code"] == 0, first.text
    event = first.json()["data"]
    assert event["event"] == "user_inputs" and event["data"]["inputs"]["approval"]["name"] == "Approval" and event["data"]["tips"] == "Approve"
    stored = _stored(env, agent_id)
    assert json.loads(stored["dsl"])["path"][0] == "UserFillUp:form" and stored["message"][-1]["runtime_pause"]["tips"] == "Approve"
    second = env["client"].post(url, headers=headers, json={"session_id": stored["id"], "query": "resume", "stream": False, "inputs": {"approval": {"type": "line", "value": "yes"}}}, timeout=30)
    assert second.json()["code"] == 0 and second.json()["data"]["data"]["content"] == "form complete", second.text
    assert _stored(env, agent_id)["round"] == 2


@pytest.mark.parametrize("failure", ["empty", "exception", "event", "write"])
def test_beta_http_failure_never_commits_success(release_api: dict[str, Any], resource_ledger: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    env = release_api
    agent_id, headers = _agent(env, resource_ledger)
    before = read_state(env, agent_id)
    original_run = Canvas.run

    async def faulty_run(self: Canvas, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        if failure == "empty":
            return
        async with aclosing(original_run(self, **kwargs)) as events:
            async for event in events:
                yield event
                if failure == "exception" and event["event"] == "message":
                    raise RuntimeError("controlled beta failure")
        if failure == "event":
            yield {"event": "error", "data": {"error": "controlled late failure"}}

    monkeypatch.setattr(Canvas, "run", faulty_run)
    if failure == "write":
        append_message = API4ConversationService.append_message

        def fail_success(cls: type[API4ConversationService], db: Session, cid: str, conv: dict[str, Any]) -> int:
            return append_message(db, cid, conv) if conv.get("errors") else 0

        monkeypatch.setattr(API4ConversationService, "append_message", classmethod(fail_success))
    response = env["client"].post(f"{env['base']}/api/v1/agentbots/{agent_id}/completions", headers=headers, json={"query": "failure", "stream": False}, timeout=30)
    assert response.json()["code"] != 0 and "data" not in response.json(), response.text
    stored = _stored(env, agent_id)
    assert stored["errors"] and stored["round"] == 1 and [message["role"] for message in stored["message"]] == ["user"]
    assert read_state(env, agent_id) == before


def test_beta_http_auth_and_foreign_owner_denial_have_no_session_writes(release_api: dict[str, Any], resource_ledger: list[dict[str, Any]]) -> None:
    env = release_api
    agent_id, _ = _agent(env, resource_ledger)
    foreign_beta = uuid4().hex
    with Session(env["engine"]) as db:
        token = db.scalar(sa.select(APIToken).where(APIToken.token == env["keys"][1]))
        token.beta = foreign_beta
        db.commit()
    before = read_state(env, agent_id)
    url = f"{env['base']}/api/v1/agentbots/{agent_id}/completions"
    for credential in ["", "Bearer invalid", f"Bearer {foreign_beta}"]:
        response = env["client"].post(url, headers={"Authorization": credential}, json={"query": "denied", "stream": False}, timeout=30)
        assert response.status_code == 200 and response.headers["Content-Type"].startswith("application/json")
        if credential == f"Bearer {foreign_beta}":
            assert response.json() == {"code": 102, "message": "Agent not found."}
        else:
            assert response.headers["Cache-Control"] == "no-store"
            assert response.json() == {"code": 102, "message": "Authorization is not valid!"}
    with Session(env["engine"]) as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(API4Conversation).where(API4Conversation.dialog_id == agent_id)) == 0
        assert db.scalar(sa.select(sa.func.count()).select_from(UserCanvasVersion).where(UserCanvasVersion.user_canvas_id == agent_id)) == len(before["versions"])
    assert not env["task_ids"] and read_state(env, agent_id) == before


def test_beta_tool_logs_require_ownership_and_hide_private_fields(release_api: dict[str, Any], resource_ledger: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    env = release_api
    agent_id, headers = _agent(env, resource_ledger)
    message_id, task_id, foreign_beta = uuid4().hex, uuid4().hex, uuid4().hex
    canvas = Canvas(json.dumps(message_dsl("hello")), env["owners"][0], task_id=task_id, canvas_id=agent_id)
    canvas.message_id = message_id
    log_key, index_key = f"{task_id}-{message_id}-logs", f"agent-log-task:{agent_id}:{message_id}"
    url = f"{env['base']}/api/v1/agentbots/{agent_id}/logs/{message_id}"
    client = env["client"]
    with Session(env["engine"]) as db:
        db.execute(sa.update(APIToken).where(APIToken.token == env["keys"][1]).values(beta=foreign_beta))
        db.commit()
    try:
        assert client.get(url, headers=headers, timeout=15).json() == {"code": 0, "data": {}}
        canvas.tool_use_callback("Message:answer", "lookup", {"secret": "private input"}, "private output", 0.3)
        response = client.get(url, headers=headers, timeout=15)
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
        step = response.json()["data"][0]
        assert step["component_id"] == "Message:answer" and step["trace"] == [{"tool_name": "lookup", "path": canvas.get_component_name("Message:answer"), "elapsed_time": 0.3}]
        assert "private" not in response.text
        builder = client.get(url.replace("/agentbots/", "/agents/"), timeout=15)
        assert builder.json()["data"][0]["trace"][0]["result"] == "private output"
        reads: list[str] = []
        redis = REDIS_CONN.REDIS
        original_get = redis.get

        def record_read(key: str) -> Any:
            if key in {index_key, log_key}:
                reads.append(key)
            return original_get(key)

        monkeypatch.setattr(redis, "get", record_read)
        assert client.get(url, headers=headers, timeout=15).status_code == 200
        assert reads == [index_key, log_key]
        reads.clear()
        for credential in ("invalid", env["jwts"][0], env["keys"][0]):
            refused = client.get(url, headers={"Authorization": f"Bearer {credential}"}, timeout=15)
            assert refused.status_code == 200 and refused.headers["Cache-Control"] == "no-store"
            assert refused.json() == {"code": 102, "message": "Authorization is not valid!"}
        foreign = {"Authorization": f"Bearer {foreign_beta}"}
        for endpoint in (url, f"{env['base']}/api/v1/agentbots/{agent_id}/inputs"):
            assert client.get(endpoint, headers=foreign, timeout=15).json() == {"code": 102, "message": "Agent not found."}
        for stream in (True, False):
            denied = client.post(f"{env['base']}/api/v1/agentbots/{agent_id}/completions", json={"stream": stream}, headers=foreign, timeout=15)
            assert denied.json() == {"code": 102, "message": "Agent not found."}
            assert "text/event-stream" not in denied.headers["Content-Type"]
        with Session(env["engine"]) as db:
            assert db.scalar(sa.select(sa.func.count()).select_from(API4Conversation).where(API4Conversation.dialog_id == agent_id)) == 0
            db.execute(sa.update(APIToken).where(APIToken.token == env["keys"][0]).values(source="agent", dialog_id=uuid4().hex))
            db.commit()
        refused = client.get(url, headers=headers, timeout=15)
        assert refused.status_code == 200 and refused.headers["Cache-Control"] == "no-store"
        assert refused.json() == {"code": 102, "message": "Authorization is not valid!"}
        assert not reads
    finally:
        REDIS_CONN.delete(log_key)
        REDIS_CONN.delete(index_key)
        canvas._thread_pool.shutdown()


def test_agent_log_scope_expiry_and_invalid_records(release_api: dict[str, Any], resource_ledger: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    env = release_api
    agent, headers = _agent(env, resource_ledger)
    client, redis = env["client"], REDIS_CONN.REDIS
    task, message = uuid4().hex, uuid4().hex
    shared = f"{env['base']}/api/v1/agentbots/{agent}/logs/{message}"
    private = shared.replace("/agentbots/", "/agents/")
    keys = (f"agent-log-task:{agent}:{message}", f"{task}-{message}-logs", f"{agent}-{message}-logs")
    index, trace, forged = keys
    env["reserve_redis_keys"](*keys)
    row = [{"component_id": "step", "trace": [{"tool_name": "lookup", "result": "private", "arguments": {"key": "private"}, "path": "Search", "elapsed_time": 0.12}]}]
    redis.set(forged, json.dumps(row))
    for route, auth, code in ((shared, headers, "code"), (private, {}, "retcode")):
        redis.delete(index, trace)
        for entry in (None, json.dumps(task)):
            if entry is not None:
                redis.set(index, entry)
            empty = client.get(route, headers=auth, timeout=15)
            assert empty.json()[code] == 0 and empty.json()["data"] == {} and empty.headers["Cache-Control"] == "no-store"
        redis.set(trace, json.dumps(row))
        response = client.get(route, headers=auth, timeout=15)
        assert response.json()[code] == 0 and ("private" in response.text) is (route == private)
        assert client.get(route.replace(message, "invalid"), headers=auth, timeout=15).json()[code] != 0
        for bad in ("", "null", "{}", "[{}]", '[{"component_id":"step","trace":[{"tool_name":"secret","path":["private"]}]}]'):
            redis.set(trace, bad)
            failed = client.get(route, headers=auth, timeout=15)
            assert failed.json()[code] != 0 and "private" not in failed.text and failed.headers["Cache-Control"] == "no-store"
        redis.set(index, json.dumps("forged-key"))
        assert client.get(route, headers=auth, timeout=15).json()[code] != 0
    redis.set(index, json.dumps(task))
    redis.set(trace, json.dumps(row))
    with Session(env["engine"]) as db:
        db.execute(sa.update(APIToken).where(APIToken.token == env["keys"][0]).values(source="agent", dialog_id=agent))
        db.commit()
    assert client.get(shared, headers=headers, timeout=15).json()["data"][0]["trace"] == [{"tool_name": "lookup", "path": "Search", "elapsed_time": 0.12}]

    original_get = redis.get
    reads = []

    def unavailable(key: str) -> Any:
        if key in keys:
            reads.append(key)
            raise ConnectionError("private details")
        return original_get(key)

    with monkeypatch.context() as blocked:
        blocked.setattr(redis, "get", unavailable)
        failed = client.get(shared, headers=headers, timeout=15)
        assert failed.json()["code"] != 0 and "private" not in failed.text and reads == [index]
        reads.clear()
        with Session(env["engine"]) as db:
            db.execute(sa.update(UserCanvas).where(UserCanvas.id == agent).values(canvas_category="dataflow_canvas"))
            db.commit()
        rejected = client.get(shared, headers=headers, timeout=15)
        assert rejected.json() == {"code": 102, "message": "Agent not found."} and not reads
        with Session(env["engine"]) as db:
            db.execute(sa.update(UserCanvas).where(UserCanvas.id == agent).values(canvas_category="agent_canvas"))
            db.execute(sa.update(APIToken).where(APIToken.token == env["keys"][0]).values(source="chat"))
            db.commit()
        assert client.get(shared, headers=headers, timeout=15).json() == {"code": 102, "message": "Authorization is not valid!"} and not reads


def test_beta_inputs_follow_selected_release_and_ignore_stale_canvas_fields(release_api: dict[str, Any], resource_ledger: list[dict[str, Any]]) -> None:
    env = release_api
    agent_id, headers = _agent(env, resource_ledger)
    owner = f"{env['base']}/api/v1/agents/{agent_id}/components/begin/input-form"
    public = f"{env['base']}/api/v1/agentbots/{agent_id}/inputs"
    variants = [(True, "published", "conversational", {"topic": {"name": "Topic", "type": "line", "value": None}}), (False, "draft", "task", {})]
    for release, title, mode, inputs in variants:
        dsl = message_dsl(title)
        obj = dsl["components"]["begin"]["obj"]
        obj.update(input_form={"wrong": "ignored"}, mode="stale", prologue="stale")
        obj["params"].update(mode=mode, inputs=inputs)
        update(env, agent_id, {"dsl": json.dumps(dsl), "release": release})
        form = env["client"].get(owner, timeout=15).json()
        assert form["retcode"] == 0 and form["data"] == inputs
    before = read_state(env, agent_id)
    for release, title, mode, inputs in variants:
        reply = env["client"].get(public, params={"release": str(release).lower()}, headers=headers, timeout=15)
        assert reply.status_code == 200 and reply.json()["code"] == 0
        data = reply.json()["data"]
        assert (data["prologue"], data["mode"], data["inputs"]) == (title, mode, inputs)
        assert data["title"] == before["title"] and "stale" not in reply.text
    assert env["client"].get(public, headers=headers, timeout=15).json()["data"]["prologue"] == "draft"
    assert read_state(env, agent_id) == before
    with Session(env["engine"]) as reader:
        assert reader.scalar(sa.select(sa.func.count()).select_from(API4Conversation).where(API4Conversation.dialog_id == agent_id)) == 0


@pytest.mark.parametrize("shared", [False, True])
def test_stream_keeps_node_identity_when_diagnostics_are_not_serializable(release_api: dict[str, Any], resource_ledger: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, shared: bool) -> None:
    env = release_api
    agent_id, beta = _agent(env, resource_ledger)
    run = Canvas.run

    async def with_bad_snapshot(self: Canvas, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        async with aclosing(run(self, **kwargs)) as events:
            async for event in events:
                if event["event"] in ("node_started", "node_finished") and event["data"]["component_id"] == "Message:answer":
                    bad = object() if event["event"] == "node_started" else float("nan")
                    yield {**event, "data": {**event["data"], "inputs": {"private": bad}}}
                else:
                    yield event

    monkeypatch.setattr(Canvas, "run", with_bad_snapshot)
    path = f"/api/v1/agentbots/{agent_id}/completions" if shared else "/api/v1/agents/chat/completions"
    body = {"query": "What happened?", "stream": True, **({} if shared else {"agent_id": agent_id})}
    response = env["client"].post(env["base"] + path, headers=beta if shared else {}, json=body, timeout=30)
    assert response.status_code == 200 and response.text.endswith("data:[DONE]\n\n"), response.text
    assert "private" not in response.text and "NaN" not in response.text
    frames = sse_events(response.text)
    assert not any(frame["event"] == "error" for frame in frames)
    nodes = [frame for frame in frames if frame["event"] in ("node_started", "node_finished") and frame["data"]["component_id"] == "Message:answer"]
    assert [node["event"] for node in nodes] == ["node_started", "node_finished"]
    assert all(node["data"] == {"component_id": "Message:answer", "component_type": "Message", "component_name": ""} for node in nodes)
    for field in ("task_id", "run_id", "session_id", "message_id"):
        assert nodes[0][field] and nodes[0][field] == nodes[1][field]
    assert "".join(frame["data"]["content"] for frame in frames if frame["event"] == "message") == "published answer"
    assert _stored(env, agent_id)["message"][-1]["content"] == "published answer"
