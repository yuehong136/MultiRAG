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
from minio import Minio
from sqlalchemy.orm import Session

from api.db import CanvasCategory
from api.db.db_models import Task
from common import resources, settings
from common.config_utils import CONFIGS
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
    # Objects go to an owned bucket through an owned storage object. Patching the shared
    # storage singleton instead leaves a bound `put` on it after undo, which every later
    # copy of it inherits, and in single-bucket mode the shared bucket is not ours to write.
    cfg = CONFIGS["minio"]
    client = Minio(cfg["host"], access_key=cfg["user"], secret_key=str(cfg["password"]), secure=str(cfg.get("secure", False)).lower() in {"true", "1", "yes"})
    owned_bucket = "pipeline-preview-" + uuid4().hex
    storage = object.__new__(type(settings.STORAGE_IMPL))
    storage.conn, storage.bucket, storage.prefix_path = client, owned_bucket, ""
    put = storage.put
    objects: set[tuple[str, str]] = set()
    tasks: set[str] = set()

    def reserve_object(bucket: str, key: str, *args: Any, **kwargs: Any) -> Any:
        assert not storage.obj_exist(bucket, key)
        journal.event("reserve-preview-object", bucket=bucket, key=key)
        objects.add((bucket, key))
        return put(bucket, key, *args, **kwargs)

    def reserve_task(db: Session, task_id: str, info: dict[str, Any]) -> None:
        tasks.add(task_id)
        update_progress(db, task_id, info)

    storage.put = reserve_object
    update_progress = task_executor.TaskService.update_progress
    monkeypatch.setattr(task_executor.TaskService, "update_progress", staticmethod(reserve_task))
    monkeypatch.setitem(resources._state, "storage", storage)
    journal.event("reserve-preview-bucket", bucket=owned_bucket)
    client.make_bucket(owned_bucket)
    try:
        response = env["client"].post(env["base"] + "/api/v1/agents", json={"title": "Preview", "dsl": json.dumps(pipeline_dsl()), "canvas_category": CanvasCategory.DataFlow}, timeout=30)
        assert response.status_code == 200 and response.json()["retcode"] == 0, response.text
        env.update(queue=queue, flow_id=response.json()["data"]["id"], journal=journal)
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
        # Anything left was written without a reservation: remove it, then fail.
        unreserved = [item.object_name for item in client.list_objects(owned_bucket, recursive=True)]
        for name in unreserved:
            client.remove_object(owned_bucket, name)
        client.remove_bucket(owned_bucket)
        assert not client.bucket_exists(owned_bucket)
        journal.event("cleanup-preview", task_ids=sorted(tasks), object_count=len(objects), unreserved=unreserved, absent=True)
        assert not unreserved, unreserved
