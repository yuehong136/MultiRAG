"""Dataflow pipeline DSL and the registered pipeline HTTP environment shared by the Dataflow suites.

Using modules also import `release_api` from tests.support.agent_update_release: `pipeline_api` builds on it.
"""

import json
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
import uvicorn  # noqa: F401 -- load before Canvas patches asyncio
from sqlalchemy.orm import Session

from api.db import CanvasCategory
from api.db.db_models import Task
from common import settings
from common.constants import SVR_CONSUMER_GROUP_NAME
from core.svr import task_executor
from core.utils.redis_conn import REDIS_CONN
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
