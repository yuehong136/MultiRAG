"""The user CLI lists ingestion jobs only for its own accessible documents."""

from typing import Any
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import Task
from tests.support.dataset_management_http import management_api as management_api
from tests.support.dataset_management_http import request_api, sql_state
from tests.support.resource_journal import ResourceJournal


def test_list_ingestion_tasks_scope(management_api: dict[str, Any]) -> None:
    env = management_api
    path = "/datasets/ingestion/tasks"
    tasks = [uuid4().hex for _ in range(4)]
    journal = ResourceJournal("ingestion-task-list")
    journal.event("reserve-sql", database=env["engine"].url.database, tasks=tasks)

    def snapshot() -> list[Any]:
        with env["engine"].connect() as db:
            return list(db.execute(sa.select(Task.__table__).where(Task.id.in_(tasks)).order_by(Task.id)))

    try:
        with Session(env["engine"]) as db:
            for identifier, doc, kind, progress in zip(tasks, [*env["documents"], env["documents"][0]], ["", "dataflow", "", "graphrag"], [0.3, 1, -1, 0], strict=True):
                db.add(Task(id=identifier, doc_id=doc, task_type=kind, progress=progress, progress_msg="private diagnostic"))
            db.commit()
        before = (snapshot(), sql_state(env))
        assert request_api(env, "GET", path, payload={}).status_code == 401
        for kind in ["jwt", "keys"]:
            credential = env[kind][0]
            response = request_api(env, "GET", path, credential=credential, payload={"dataset_id": None})
            assert response.status_code == 200 and response.json()["code"] == 0
            assert "private diagnostic" not in response.text
            assert {item["id"]: item["status"] for item in response.json()["data"]} == {tasks[0]: "RUNNING", tasks[1]: "COMPLETED"}
            selected = request_api(env, "GET", path, credential=credential, payload={"dataset_id": env["datasets"][0]}).json()
            assert selected["code"] == 0 and [row["id"] for row in selected["data"]] == tasks[:1]
            denied = request_api(env, "GET", path, credential=credential, payload={"dataset_id": env["datasets"][2]}).json()
            assert denied["code"] != 0 and not denied.get("data")
            member = request_api(env, "GET", path, credential=env[kind][2], payload={"dataset_id": env["datasets"][0]}).json()
            assert member["code"] == 0 and member["data"] == []
        assert (snapshot(), sql_state(env)) == before
    finally:
        with env["engine"].begin() as db:
            db.execute(sa.delete(Task).where(Task.id.in_(tasks)))
        assert not snapshot()
        journal.event("sql-cleanup-readback", remaining=0)
