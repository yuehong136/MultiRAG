"""Exercise the Dataflow JSON response, worker, cancellation and short-lived preview."""

import asyncio
import json
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
import uvicorn  # noqa: F401 -- load before Canvas patches asyncio
from sqlalchemy.orm import Session

from api.db import CanvasCategory
from api.db.db_models import PipelineOperationLog, Task, UserCanvas
from common import settings
from common.constants import SVR_CONSUMER_GROUP_NAME
from core.svr import task_executor
from core.utils.redis_conn import REDIS_CONN
from core.utils.task_runtime import read_binding
from tests.support.agent_update_release import release_api as release_api
from tests.support.resource_journal import ResourceJournal


def pipeline_dsl() -> dict[str, Any]:
    setups = {"text&code": {"suffix": ["txt"], "output_format": "json"}}
    return {
        "components": {
            "File": {"obj": {"component_name": "File", "params": {}}, "downstream": ["Parser:initial"], "upstream": []},
            "Parser:initial": {"obj": {"component_name": "Parser", "params": {"setups": setups}}, "downstream": [], "upstream": ["File"]},
        },
        "graph": {
            "nodes": [
                {"id": "File", "type": "beginNode", "data": {"label": "File", "name": "File", "form": {}}, "position": {"x": 50, "y": 50}},
                {
                    "id": "Parser:initial",
                    "type": "ragNode",
                    "data": {"label": "Parser", "name": "Parser_0", "form": {"setups": [{"fileFormat": "text&code", **setups["text&code"]}]}},
                    "position": {"x": 375, "y": 50},
                },
            ],
            "edges": [{"id": "edge", "source": "File", "sourceHandle": "start", "target": "Parser:initial", "targetHandle": "end"}],
        },
        "path": [],
    }


@pytest.fixture
def pipeline_api(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    env = release_api
    journal = ResourceJournal("pipeline-worker")
    queue = "preview-" + uuid4().hex
    env["reserve_redis_keys"](queue)
    monkeypatch.setattr(settings, "get_svr_queue_name", lambda priority: queue)
    monkeypatch.setattr(settings, "get_svr_queue_names", lambda: [queue])
    monkeypatch.setattr(task_executor, "UNACKED_ITERATOR", None)
    monkeypatch.setattr(task_executor, "CONSUMER_NAME", queue)
    journal.event("reserve-stream-consumer", queue=queue, group=SVR_CONSUMER_GROUP_NAME, consumer=queue)
    storage = settings.STORAGE_IMPL
    put = storage.put
    objects: set[tuple[str, str]] = set()
    buckets: set[str] = set()
    tasks: set[str] = set()

    def reserve_object(bucket: str, key: str, *args: Any, **kwargs: Any) -> Any:
        if not storage.bucket and bucket not in buckets:
            assert not storage.conn.bucket_exists(bucket)
            buckets.add(bucket)
        assert not storage.obj_exist(bucket, key)
        journal.event("reserve-preview-object", bucket=bucket, key=key)
        objects.add((bucket, key))
        return put(bucket, key, *args, **kwargs)

    def reserve_task(db: Session, task_id: str, info: dict[str, Any]) -> None:
        tasks.add(task_id)
        update_progress(db, task_id, info)

    update_progress = task_executor.TaskService.update_progress
    monkeypatch.setattr(task_executor.TaskService, "update_progress", staticmethod(reserve_task))
    monkeypatch.setattr(storage, "put", reserve_object)
    response = env["client"].post(env["base"] + "/api/v1/agents", json={"title": "Preview", "dsl": json.dumps(pipeline_dsl()), "canvas_category": CanvasCategory.DataFlow}, timeout=30)
    assert response.status_code == 200 and response.json()["retcode"] == 0, response.text
    flow_id = response.json()["data"]["id"]
    env.update(queue=queue, flow_id=flow_id, journal=journal)
    try:
        yield env
    finally:
        tasks.update(json.loads(entry["message"])["id"] for _, entry in REDIS_CONN.REDIS.xrange(queue))
        with Session(env["engine"]) as writer:
            writer.execute(sa.delete(Task).where(Task.id.in_(tasks)))
            writer.commit()
        with Session(env["engine"]) as reader:
            assert not reader.scalars(sa.select(Task.id).where(Task.id.in_(tasks))).all()
        for bucket, key in objects:
            storage.rm(bucket, key)
            assert storage.obj_exist(bucket, key) is False
        for bucket in buckets:
            storage.conn.remove_bucket(bucket)
            assert not storage.conn.bucket_exists(bucket)
        journal.event("cleanup-preview", task_ids=sorted(tasks), object_count=len(objects), absent=True)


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
    for case in ["success", "cancel", "failure"]:
        accepted = submit([] if case == "failure" else [{**file, "name": "wrong.pdf", "created_by": env["owners"][1]}])
        assert accepted["retcode"] == 0, accepted
        task_id = accepted["data"]["message_id"]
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
            assert end["dsl"]["components"]["Parser:initial"]["obj"]["params"]["outputs"]["json"]["value"] == output["json"]
            assert client.post(f"{base}/tasks/{task_id}/cancel", timeout=30).json()["retcode"] == 0
            assert not redis.exists(task_id + "-cancel")
        assert not client.get(logs, headers={"Authorization": "Bearer " + env["foreign_jwt"]}, timeout=30).json().get("data")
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
