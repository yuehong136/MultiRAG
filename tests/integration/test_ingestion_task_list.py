"""The user CLI lists ingestion jobs only for its own accessible documents."""

import importlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from api.db.db_models import Document, Knowledgebase, Task, get_async_db
from api.db.services.task_service import TaskService, has_canceled
from common.constants import TaskStatus
from core.utils.task_runtime import TASK_CANCEL_MARKER, checkpoint_key, runtime_redis
from tests.integration.test_sandbox_provider_settings import sandbox_admin_runtime as sandbox_admin_runtime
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


def test_remove_ingestion_tasks_is_owned_state_checked_and_atomic(management_api: dict[str, Any]) -> None:
    env = management_api
    path = "/datasets/ingestion/tasks"
    tasks = [uuid4().hex for _ in range(7)]
    journal = ResourceJournal("ingestion-task-remove")
    key = f"dataflow:{tasks[1]}:checkpoint"
    redis = runtime_redis()
    journal.event("reserve-sql", database=env["engine"].url.database, tasks=tasks, redis_keys=[key])
    assert redis.set(key, "owned", nx=True, ex=600)

    def snapshot() -> list[Any]:
        with env["engine"].connect() as db:
            return list(db.execute(sa.select(Task.__table__).where(Task.id.in_(tasks)).order_by(Task.id)))

    try:
        with Session(env["engine"]) as db:
            for index, (doc, kind, progress) in enumerate([(0, "", 0), (1, "dataflow", 1), (0, "", 0.3), (0, "", -1), (2, "", 1), (0, "graphrag", 1), (0, "", 1)]):
                db.add(Task(id=tasks[index], doc_id=env["documents"][doc], task_type=kind, progress=progress, chunk_ids="live" if index == 6 else ""))
            db.commit()
        before, untouched = snapshot(), sql_state(env)
        assert request_api(env, "DELETE", path, payload={"tasks": tasks[:1]}).status_code == 401
        for kind in ["jwt", "keys"]:
            credential = env[kind][0]
            for invalid in [[], [" "], [tasks[0]] * 2, [None], ["x" * 33]]:
                reply = request_api(env, "DELETE", path, credential=credential, payload={"tasks": invalid})
                assert reply.status_code == 422 or reply.json()["code"] != 0
            for other in [tasks[2], tasks[4], tasks[5], tasks[6], uuid4().hex]:
                reply = request_api(env, "DELETE", path, credential=credential, payload={"tasks": [tasks[0], other]})
                assert reply.json()["code"] == (409 if other in (tasks[2], tasks[6]) else 404)
            for user in [1, 2]:
                reply = request_api(env, "DELETE", path, credential=env[kind][user], payload={"tasks": tasks[:1]})
                assert reply.json()["code"] != 0
        assert snapshot() == before and sql_state(env) == untouched
        assert redis.exists(key)
        for credential, selected in [(env["jwt"][0], tasks[:2]), (env["keys"][0], tasks[3:4])]:
            reply = request_api(env, "DELETE", path, credential=credential, payload={"tasks": selected})
            assert reply.json() == {"code": 0, "data": [{"task_id": task, "remove": "success"} for task in selected]}
            assert request_api(env, "DELETE", path, credential=credential, payload={"tasks": selected}).json()["code"] != 0
        assert not redis.exists(key)
        assert snapshot() == [row for row in before if row.id not in {tasks[0], tasks[1], tasks[3]}]
        assert sql_state(env) == untouched
    finally:
        redis.delete(key)
        assert not redis.exists(key)
        journal.event("redis-cleanup-readback", keys=[key], absent=True)
        with env["engine"].begin() as db:
            db.execute(sa.delete(Task).where(Task.id.in_(tasks)))
        assert not snapshot()
        journal.event("sql-cleanup-readback", remaining=0)


def test_stop_selected_tasks_preserves_siblings_and_rejects_mixed_ownership(management_api: dict[str, Any]) -> None:
    env = management_api
    tasks = [uuid4().hex for _ in range(4)]
    keys = [f"{task}-cancel" for task in tasks]
    redis = runtime_redis()
    assert not redis.exists(*keys)
    journal = ResourceJournal("ingestion-task-stop")
    journal.event("reserve-sql", database=env["engine"].url.database, tasks=tasks, redis_keys=keys)
    doc_id = env["documents"][0]
    path = "/datasets/ingestion/tasks"
    try:
        with Session(env["engine"]) as db:
            db.execute(sa.update(Document).where(Document.id == doc_id).values(run=TaskStatus.RUNNING.value))
            for task, doc, progress in zip(tasks, [0, 0, 0, 2], [0, 0.4, 1, 0], strict=True):
                db.add(Task(id=task, doc_id=env["documents"][doc], task_type="", progress=progress, chunk_ids="kept"))
            db.commit()
        before = sql_state(env)
        assert request_api(env, "PUT", path, payload={"tasks": tasks[:1]}).status_code == 401
        for invalid in [[tasks[0], tasks[3]], tasks[1:3], [tasks[0], uuid4().hex]]:
            assert request_api(env, "PUT", path, credential=env["keys"][0], payload={"tasks": invalid}).json()["code"] != 0
        assert not redis.exists(*keys)
        assert before == sql_state(env)
        # A competing cancellation must not publish a partial selection or
        # remove somebody else's flag on rollback.
        assert redis.set(keys[1], "competing", nx=True, ex=60)
        conflict = request_api(env, "PUT", path, credential=env["jwt"][0], payload={"tasks": tasks[:2]})
        assert conflict.json()["code"] == 409 and not redis.exists(keys[0])
        assert redis.get(keys[1]) in ("competing", b"competing")
        redis.delete(keys[1])
        assert before == sql_state(env)
        with Session(env["engine"]) as db:
            assert db.scalar(sa.select(Task.progress).where(Task.id == tasks[0])) == 0
        for credential, selected in [(env["jwt"][0], tasks[:1]), (env["keys"][0], tasks[:2])]:
            r = request_api(env, "PUT", path, credential=credential, payload={"tasks": selected})
            assert r.json() == {"code": 0, "data": [{"id": task, "status": "STOPPED"} for task in selected]}
            with Session(env["engine"]) as db:
                TaskService.update_progress(db, tasks[0], {"progress": 1, "progress_msg": "late"})
                db.commit()
                for task in selected:
                    job = db.get(Task, task)
                    assert job and job.progress < 0 and TASK_CANCEL_MARKER in job.progress_msg and job.chunk_ids == "kept" and has_canceled(task)
                assert db.scalar(sa.select(Document.run).where(Document.id == doc_id)) == (TaskStatus.RUNNING if len(selected) == 1 else TaskStatus.CANCEL)
                if len(selected) == 1:
                    assert not redis.exists(keys[1])
                    assert db.scalar(sa.select(Task.progress).where(Task.id == tasks[1])) > 0
        assert not redis.exists(*keys[2:])
        rows = request_api(env, "GET", path, credential=env["keys"][0], payload={}).json()["data"]
        assert {row["id"] for row in rows if row["status"] == "STOPPED"} == set(tasks[:2])
    finally:
        redis.delete(*keys)
        with env["engine"].begin() as db:
            db.execute(sa.delete(Task).where(Task.id.in_(tasks)))
        assert not redis.exists(*keys)
        journal.event("cleanup-readback", remaining=0)


def test_admin_ingestion_actions_and_terminal_fences(
    sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, sa.Engine], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    http, headers, sessions, engine = sandbox_admin_runtime
    async_engine = create_async_engine(engine.url, poolclass=sa.pool.NullPool)
    factory = async_sessionmaker(async_engine, expire_on_commit=False)

    async def session() -> AsyncIterator[AsyncSession]:
        async with factory() as db:
            yield db

    http.app.dependency_overrides[get_async_db] = session
    path = "/api/v1/admin/ingestion/tasks"
    owner, kb, doc, task, other = "owned-sandbox-user", *(uuid4().hex for _ in range(4))
    redis = runtime_redis()
    checkpoint = checkpoint_key(task)
    keys = [checkpoint, f"{task}-cancel", f"{other}-cancel"]
    journal = ResourceJournal("admin-ingestion")
    journal.event("reserve-sql", database=engine.url.database, tasks=[task, other], redis_keys=keys)
    assert not redis.exists(*keys)
    try:
        with sessions() as db:
            db.add(Knowledgebase(id=kb, name="ingestion", tenant_id=owner, created_by=owner, embd_id="embedding"))
            db.add(Document(id=doc, name="source.txt", type="txt", parser_id="naive", kb_id=kb, created_by=owner, run=TaskStatus.RUNNING.value))
            db.add(Task(id=task, doc_id=doc, task_type="dataflow", progress=0.4))
            db.add(Task(id=other, doc_id=doc, task_type="", progress=1, chunk_ids="in-use"))
            db.commit()
        assert redis.set(checkpoint, '{"path":["File","Parser"],"outputs":["secret"]}', ex=300, nx=True)
        payload = {"tasks": [task]}
        for denied in ({}, headers["user"]):
            for verb in ("GET", "PUT", "DELETE"):
                assert http.request(verb, path, headers=denied, **({"json": payload} if verb != "GET" else {})).status_code in (401, 403)
        admin = headers["admin"]
        assert http.request("GET", path, headers=admin, json={"email": "user@sandbox.invalid"}).status_code == 501
        listing = http.get(path, headers=admin)
        assert "secret" not in listing.text
        # Exercise grammar, request serialization, JWT and the registered routes.
        # Only the socket transport is replaced by the ASGI test client.
        monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "admin/client"))
        cli = importlib.import_module("multirag_cli")
        client = cli.HttpClient(host="127.0.0.1", port=1)
        client.login_token = admin["Authorization"]
        shell = cli.MultiRAGCLI()
        shell.multirag_client = cli.MultiRAGClient(client, "admin")

        def send(session: requests.Session, prepared: requests.PreparedRequest, **kwargs: Any) -> Any:
            assert urlsplit(prepared.url).path == path
            return http.request(prepared.method, path, headers=prepared.headers, content=prepared.body)

        monkeypatch.setattr(requests.Session, "send", send)

        def run(command: str) -> list[dict[str, Any]]:
            capsys.readouterr()
            shell.execute_command(shell.parse_command(command))
            return json.loads(capsys.readouterr().out)

        assert run("LIST INGESTION TASKS;") == listing.json()["data"]
        with pytest.raises(ValueError):
            run(f"STOP INGESTION TASKS '{task} {task}';")
        with pytest.raises(RuntimeError, match="state"):
            run(f"REMOVE INGESTION TASKS '{task}';")
        row = next(r for r in listing.json()["data"] if r["id"] == task)
        assert row == {"id": task, "user_id": owner, "user": "user@sandbox.invalid", "document_id": doc, "status": "RUNNING", "step": 2}
        assert http.request("DELETE", path, headers=admin, json=payload).status_code == 409
        assert http.put(path, headers=admin, json={"tasks": [task, uuid4().hex]}).status_code == 404
        assert http.put(path, headers=admin, json={"tasks": [task, other]}).status_code == 409
        assert redis.exists(*keys) == 1
        assert run(f"STOP INGESTION TASKS '{task}';") == [{"task_id": task, "status": "STOPPED"}]
        assert http.put(path, headers=admin, json=payload).json()["data"] == [{"task_id": task, "status": "STOPPED"}]
        assert not redis.exists(checkpoint) and redis.exists(keys[1])
        with sessions() as reader:
            assert reader.get(Task, task).progress == -1 and reader.get(Document, doc).run == TaskStatus.CANCEL.value
        assert run(f"REMOVE INGESTION TASKS '{task}';") == [{"task_id": task, "remove": "success"}]
        assert http.request("DELETE", path, headers=admin, json=payload).status_code == 404
        with sessions() as reader:
            assert reader.get(Task, task) is None and reader.get(Task, other).chunk_ids == "in-use"
    finally:
        http.app.dependency_overrides.pop(get_async_db)
        redis.delete(*keys)
        assert not redis.exists(*keys)
        journal.event("cleanup-readback", remaining=0)
