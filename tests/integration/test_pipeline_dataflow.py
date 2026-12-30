"""Exercise the Dataflow JSON response, worker, cancellation and short-lived preview."""

import asyncio
import json
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
import uvicorn  # noqa: F401 -- load before Canvas patches asyncio
from sqlalchemy.orm import Session

from api.db import CanvasCategory
from api.db.db_models import API4Conversation, PipelineOperationLog, Task, UserCanvas
from common import settings
from common.constants import SVR_CONSUMER_GROUP_NAME
from core.flow.parser.parser import Parser
from core.svr import task_executor
from core.utils.redis_conn import REDIS_CONN
from core.utils.task_runtime import read_binding
from tests.support.agent_update_release import release_api as release_api
from tests.support.pipeline_dataflow import pipeline_api as pipeline_api
from tests.support.pipeline_dataflow import pipeline_dsl


def test_ingestion_only_runs_through_preview(pipeline_api: dict[str, Any]) -> None:
    env = pipeline_api
    client, flow_id = env["client"], env["flow_id"]
    base = env["base"] + "/api/v1/agents"
    url = f"{base}/{flow_id}"
    for category in (CanvasCategory.DataFlow, CanvasCategory.Agent):
        if category == CanvasCategory.Agent:
            # An ordinary Agent category must not unlock ingestion components.
            with Session(env["engine"]) as writer:
                writer.execute(sa.update(UserCanvas).where(UserCanvas.id == flow_id).values(canvas_category=category))
                writer.commit()
            forged = client.post(base + "/chat/completions", json={"agent_id": flow_id, "canvas_category": CanvasCategory.DataFlow, "stream": True}, timeout=30)
            assert forged.json()["retcode"] != 0 and "dataflow preview" in forged.json()["retmsg"]
        webhook = client.post(url + "/webhook", json={}, timeout=30)
        assert webhook.json()["retcode"] != 0 and "Dataflow" in webhook.json()["retmsg"]
        debug = client.post(url + "/components/File/debug", json={"params": {}}, timeout=30)
        assert debug.json()["retcode"] != 0 and "dataflow preview" in debug.json()["retmsg"]
        openai = {"agent_id": flow_id, "openai-compatible": True, "messages": [{"role": "user", "content": "test"}]}
        for path, body in ((url + "/sessions", {}), (base + "/chat/completions", openai)):
            response = client.post(path, json=body, timeout=30)
            assert response.status_code == 403 and "dataflow preview" in response.json()["retmsg"], response.text
    assert not REDIS_CONN.REDIS.exists(env["queue"])
    with Session(env["engine"]) as reader:
        assert not reader.scalar(sa.select(API4Conversation.id).where(API4Conversation.dialog_id == flow_id))
        assert not reader.scalar(sa.select(Task.id).where(Task.doc_id == "dataflow_x"))


def test_dataflow_response_and_terminal(pipeline_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_api
    base = env["base"] + "/api/v1"
    client, flow_id = env["client"], env["flow_id"]
    redis = REDIS_CONN.REDIS
    with Session(env["engine"]) as reader:
        assert reader.get(UserCanvas, flow_id).dsl == pipeline_dsl()
    payload = b"preview-private-text"
    response = client.post(f"{base}/agents/{flow_id}/upload", files={"file": ("input.txt", payload, "text/plain")}, timeout=30)
    assert response.json()["retcode"] == 0, response.text
    file = response.json()["data"]
    assert settings.STORAGE_IMPL.get(file["created_by"] + "-downloads", file["id"]) == payload

    def submit(files: list[dict[str, Any]]) -> dict[str, Any]:
        result = client.post(base + "/agents/chat/completions", json={"agent_id": flow_id, "files": files, "stream": True}, timeout=30)
        assert result.status_code == 200 and result.headers["content-type"].startswith("application/json")
        return result.json()

    assert submit([{"id": uuid4().hex, "created_by": env["owners"][1]}])["retcode"] != 0
    assert not redis.exists(env["queue"])
    with monkeypatch.context() as failure:
        failure.setattr(REDIS_CONN, "queue_product", lambda *args, **kwargs: False)
        rejected = submit([file])
        assert rejected["retcode"] != 0 and not rejected.get("data") and "Redis" in rejected["retmsg"]
    with Session(env["engine"]) as reader:
        rejected_task = reader.scalars(sa.select(Task).where(Task.doc_id == "dataflow_x")).one()
        assert rejected_task.progress == -1 and read_binding(rejected_task.id)[1]["state"] == "finished"
    assert not redis.exists(env["queue"])
    # Exercise a vector-bearing final component without requiring a live encoder.
    invoke = Parser._invoke
    rows: list[dict[str, Any]] = []

    async def parse_with_vectors(parser: Parser, **kwargs: Any) -> None:
        await invoke(parser, **kwargs)
        if parser.error():
            return
        row = parser.output("json")[0]
        row.update(q_4_vec=[0.1, 0.2, 0.3, 0.4], metadata=[{"vector": [1.5], "feature": "label", "person": {"type": "person_data", "value": "private-input"}}])
        rows.append(row)

    monkeypatch.setattr(Parser, "_invoke", parse_with_vectors)
    for case in ["success", "cancel", "failure"]:
        accepted = submit([] if case == "failure" else [{**file, "name": "wrong.pdf", "created_by": env["owners"][1]}])
        task_id = accepted["data"]["message_id"]
        assert accepted == {"retcode": 0, "retmsg": "success", "data": {"message_id": task_id}}
        assert isinstance(task_id, str) and task_id
        key = f"{flow_id}-{task_id}-logs"
        logs = f"{base}/agents/{flow_id}/logs/{task_id}"
        assert client.get(logs, timeout=30).json()["data"] == {}
        queued = json.loads(redis.xrevrange(env["queue"], count=1)[0][1]["message"])
        assert queued["id"] == task_id and queued["file"] == (None if case == "failure" else [file])
        if case == "cancel":
            assert client.post(f"{base}/tasks/{task_id}/cancel", timeout=30).json()["retcode"] == 0
            with Session(env["engine"]) as db:
                assert asyncio.run(task_executor.collect(db)) == (None, None)
        else:
            asyncio.run(task_executor.handle_task())
        assert redis.xpending(env["queue"], SVR_CONSUMER_GROUP_NAME)["pending"] == 0
        trace = client.get(logs, timeout=30).json()["data"]
        assert trace == json.loads(redis.get(key)) and 0 < redis.ttl(key) <= 1800
        assert trace[-1]["component_id"] == "END" and sum(t["component_id"] == "END" for t in trace) == 1
        end = trace[-1]["trace"][-1]
        assert end["progress"] == (1 if case == "success" else -1)
        assert ("[CANCEL]" in end["message"]) == (case == "cancel")
        if case == "success":
            assert [item["component_id"] for item in trace] == ["File", "Parser:initial", "END"]
            output = json.loads(end["message"])
            assert output["json"][0]["text"] == payload.decode()
            assert rows[0]["q_4_vec"] == [0.1, 0.2, 0.3, 0.4] and rows[0]["metadata"][0]["vector"] == [1.5]
            assert "private-input" not in json.dumps(end) and "q_4_vec" not in json.dumps(end)
            metadata = output["json"][0]["metadata"][0]
            assert "vector" not in metadata and metadata["feature"] == "label"
            assert end["dsl"]["components"]["Parser:initial"]["obj"]["params"]["outputs"]["json"]["value"] == output["json"]
            assert client.post(f"{base}/tasks/{task_id}/cancel", timeout=30).json()["retcode"] == 0
            assert not redis.exists(task_id + "-cancel")
        assert not client.get(logs, headers={"Authorization": "Bearer " + env["foreign_jwt"]}, timeout=30).json().get("data")
        assert redis.expire(key, 0)
        expired = client.get(logs, timeout=30)
        assert expired.json()["retcode"] == 0 and expired.json()["data"] == {} and expired.headers["Cache-Control"] == "no-store"
        with monkeypatch.context() as failure:
            original_get = redis.get

            def fail_read(name: str) -> Any:
                if name == key:
                    raise ConnectionError("private diagnostic")
                return original_get(name)

            failure.setattr(redis, "get", fail_read)
            unavailable = client.get(logs, timeout=30)
            assert unavailable.json()["retcode"] != 0 and "private diagnostic" not in unavailable.text
        with Session(env["engine"]) as reader:
            task = reader.get(Task, task_id)
            assert task.progress == end["progress"] and payload.decode() not in task.progress_msg
            assert not reader.scalar(sa.select(PipelineOperationLog.id).where(PipelineOperationLog.pipeline_id == flow_id))
        print("preview", case, "JSON/queue/trace/SQL", end["progress"], read_binding(task_id)[1]["state"])


def test_two_failed_terminal_writes_leave_failed_task_for_redelivery(pipeline_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = pipeline_api
    base = env["base"] + "/api/v1/agents"
    flow_id = env["flow_id"]
    uploaded = env["client"].post(f"{base}/{flow_id}/upload", files={"file": ("source.txt", b"payload")}, timeout=30).json()
    assert uploaded["retcode"] == 0
    response = env["client"].post(f"{base}/chat/completions", json={"agent_id": flow_id, "files": [uploaded["data"]]}, timeout=30).json()
    assert response["retcode"] == 0
    task_id = response["data"]["message_id"]
    key = f"{flow_id}-{task_id}-logs"
    redis = REDIS_CONN.REDIS
    original = REDIS_CONN.set_obj
    failed: list[int] = []

    def refuse_end(name: str, data: Any, *args: Any, **kwargs: Any) -> bool:
        if name == key and data and data[-1]["component_id"] == "END":
            failed.append(data[-1]["trace"][-1]["progress"])
            return False
        return original(name, data, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(REDIS_CONN, "set_obj", refuse_end)
        with pytest.raises(ConnectionError, match="failure could not be stored"):
            asyncio.run(task_executor.handle_task())
    assert failed == [1, -1]
    with Session(env["engine"]) as reader:
        assert reader.get(Task, task_id).progress == -1
    assert redis.xpending(env["queue"], SVR_CONSUMER_GROUP_NAME)["pending"] == 1
    assert all(item["component_id"] != "END" for item in json.loads(redis.get(key)))
    # Simulate the next worker start, which checks its pending stream first.
    monkeypatch.setattr(task_executor, "UNACKED_ITERATOR", None)
    with Session(env["engine"]) as db:
        assert asyncio.run(task_executor.collect(db)) == (None, None)
    trace = json.loads(redis.get(key))
    assert trace[-1]["component_id"] == "END" and trace[-1]["trace"][-1]["progress"] == -1
    assert redis.xpending(env["queue"], SVR_CONSUMER_GROUP_NAME)["pending"] == 0
    print("failed success and failure writes", failed, "SQL=-1, redelivered END=-1, pending=0")
