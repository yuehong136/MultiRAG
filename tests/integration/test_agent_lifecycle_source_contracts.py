"""Agent labels and source failures on scratch SQL, real Redis and object storage."""

import asyncio
import json
from collections.abc import AsyncIterator
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa

from agent.canvas import Canvas
from api.apps.services import agent_background_tasks
from api.db.db_models import Document, Task, UserCanvas, UserCanvasVersion, UserTenant
from common.constants import TaskStatus
from core.svr import task_executor
from core.utils.minio_conn import MultiRAGMinio
from core.utils.redis_conn import REDIS_CONN
from tests.support.agent_lifecycle_source import evidence as evidence
from tests.support.agent_lifecycle_source import source_env as source_env
from tests.support.agent_update_release import message_dsl


def test_canvas_label_create_update_omit_clear_and_denials(source_env: dict[str, Any], evidence: Path) -> None:
    env = source_env
    client = env["client"]
    created = client.post("/api/v1/agents", json={"title": "Tagged agent", "dsl": message_dsl("hello"), "canvas_type": "Marketing"})
    assert created.status_code == 200 and created.json()["retcode"] == 0, created.text
    canvas_id = created.json()["data"]["id"]
    env["canvas_ids"].append(canvas_id)
    (evidence / "agent.json").write_text(json.dumps({"id": canvas_id, "Redis": f"*{canvas_id}*"}))

    def read() -> tuple[Any, ...]:
        with env["sessions"]() as db:
            row = db.get(UserCanvas, canvas_id)
            assert row is not None
            return row.canvas_type, row.canvas_category, row.title, row.dsl

    assert read()[:2] == ("Marketing", "agent_canvas")
    assert client.get(f"/api/v1/agents/{canvas_id}").json()["data"]["canvas_type"] == "Marketing"
    listed = client.get("/api/v1/agents").json()
    assert listed["retcode"] == 0 and next(row for row in listed["data"]["canvas"] if row["id"] == canvas_id)["canvas_type"] == "Marketing"
    for payload, label in [({"canvas_type": "Finance"}, "Finance"), ({"title": "Renamed"}, "Finance"), ({"canvas_type": None}, "Finance"), ({"canvas_type": ""}, "")]:
        response = client.put(f"/api/v1/agents/{canvas_id}", json=payload)
        assert response.status_code == 200 and response.json()["retcode"] == 0, response.text
        assert read()[:2] == (label, "agent_canvas")
    before = read()
    for token in [env["tokens"][1], "invalid", ""]:
        response = client.put(f"/api/v1/agents/{canvas_id}", headers={"Authorization": f"Bearer {token}"}, json={"canvas_type": "Forbidden"})
        assert response.status_code == 401 or response.json()["retcode"] != 0
        assert read() == before
    for invalid in ["x" * 33, 42, {}, []]:
        response = client.put(f"/api/v1/agents/{canvas_id}", json={"canvas_type": invalid})
        assert response.status_code == 422 and read() == before
    response = client.post("/api/v1/agents", json={"title": "Default label", "dsl": message_dsl("hello"), "canvas_type": None})
    assert response.json()["retcode"] == 0, response.text
    default_id = response.json()["data"]["id"]
    env["canvas_ids"].append(default_id)
    with env["sessions"]() as db:
        assert db.get(UserCanvas, default_id).canvas_type == ""


def test_canvas_settings_write_requires_owner_even_for_shared_agents(source_env: dict[str, Any]) -> None:
    client = source_env["client"]
    owner, member, _ = source_env["owners"]
    with source_env["sessions"]() as db:
        db.add(UserTenant(id=uuid4().hex, user_id=member, tenant_id=owner, role="normal", invited_by=owner))
        db.commit()

    created = client.post("/api/v1/agents", json={"title": "Shared", "dsl": message_dsl("original"), "permission": " TEAM ", "release": True}).json()
    assert created["retcode"] == 0
    canvas_id = created["data"]["id"]
    source_env["canvas_ids"].append(canvas_id)
    path = f"/api/v1/agents/{canvas_id}"
    member_auth, foreign_auth = [{"Authorization": f"Bearer {token}"} for token in source_env["tokens"][1:]]
    assert client.get(path, headers=member_auth).json()["retcode"] == 0
    assert client.get(path, headers=foreign_auth).json()["retcode"] != 0

    def state() -> tuple[Any, ...]:
        with source_env["sessions"]() as db:
            row = db.get(UserCanvas, canvas_id)
            assert row is not None
            versions = db.scalars(sa.select(UserCanvasVersion.id).where(UserCanvasVersion.user_canvas_id == canvas_id).order_by(UserCanvasVersion.id)).all()
            return row.permission, row.title, row.avatar, row.dsl, row.user_id, row.release, versions, row.update_time, row.description

    initial = state()
    assert initial[:2] == ("team", "Shared") and initial[4:6] == (owner, True)
    settings = {"permission": "me", "title": "Private", "avatar": "new"}
    for auth in [member_auth, foreign_auth]:
        for change in [{"permission": "me"}, {"permission": "team"}, {"permission": " TEAM ", "description": "must be rejected"}, settings, {"title": "Renamed"}, {"dsl": message_dsl("changed")}]:
            response = client.put(path, headers=auth, json=change)
            assert response.status_code == 200 and response.json()["retcode"] != 0
            assert state() == initial

    for permission in ("team", " TEAM "):
        unchanged = client.put(path, json={"permission": permission}).json()
        assert unchanged["retcode"] == 0 and unchanged["data"] == {"update_time": initial[7]}
        assert state() == initial
    for invalid in ("", "  ", "public", None, 1):
        assert client.put(path, json={**settings, "permission": invalid}).status_code == 422
        assert state() == initial
    updated = client.put(path, json={**settings, "permission": " Me "}).json()
    saved = state()
    assert updated["retcode"] == 0 and updated["data"] == {"update_time": saved[7]}
    assert saved[:7] == ("me", "Private", "new", *initial[3:7])
    assert saved[8] == initial[8]
    assert client.get(path, headers=member_auth).json()["retcode"] != 0
    assert client.get(path).json()["data"]["permission"] == "me"


async def test_missing_storage_stops_worker_and_pdf_recovery_with_sql_readback(source_env: dict[str, Any], evidence: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = source_env
    shared = MultiRAGMinio()
    storage = object.__new__(type(shared))
    storage.conn, storage.bucket, storage.prefix_path = shared.conn, None, None
    bucket = f"b-source-{uuid4().hex}"
    doc_id, task_id = uuid4().hex, uuid4().hex
    manifest = {"bucket": bucket, "objects": ["empty.txt", "sibling.txt"], "missing": "missing.txt", "doc": doc_id, "task": task_id, "absent": False}
    manifest_path = evidence / "source-storage.json"
    manifest_path.write_text(json.dumps(manifest))
    with env["sessions"]() as db:
        db.add(Document(id=doc_id, kb_id=bucket, parser_id="naive", type="txt", created_by=env["owners"][0], name="source.txt", location="missing.txt"))
        db.add(Task(id=task_id, doc_id=doc_id))
        db.commit()
    storage.conn.make_bucket(bucket)
    try:
        for key, data in [("empty.txt", b""), ("sibling.txt", b"preserve sibling")]:
            storage.conn.put_object(bucket, key, BytesIO(data), len(data))
        # Restore the namespace entry so undo never materializes the lazy storage handle.
        monkeypatch.setitem(vars(task_executor.settings), "STORAGE_IMPL", storage)
        task = {
            "id": task_id,
            "doc_id": doc_id,
            "kb_id": bucket,
            "tenant_id": env["owners"][0],
            "parser_id": "naive",
            "name": "source.txt",
            "location": "missing.txt",
            "size": 0,
            "from_page": 0,
            "to_page": 1,
            "language": "English",
            "parser_config": {},
            "embd_id": "controlled",
            "llm_id": "controlled",
        }
        with env["sessions"]() as db:
            parser = AsyncMock()
            monkeypatch.setitem(task_executor.FACTORY, "naive", type("Parser", (), {"chunk": lambda *args, **kwargs: pytest.fail("missing content parsed")})())
            monkeypatch.setattr(task_executor, "LLMBundle", lambda *args, **kwargs: pytest.fail("missing source bound embedding model"))
            monkeypatch.setattr(task_executor, "get_model_config_by_type_and_name", lambda *args, **kwargs: {})
            monkeypatch.setattr(task_executor, "init_kb", AsyncMock())
            monkeypatch.setattr(task_executor, "embedding", parser)
            inserted = AsyncMock()
            monkeypatch.setattr(task_executor, "insert_chunks", inserted)
            monkeypatch.setattr(task_executor.KnowledgebaseService, "get_by_id", lambda *args: type("Dataset", (), {"name": "source", "parser_config": {}, "llm_id": ""})())
            with pytest.raises(FileNotFoundError, match="storage returned no content"):
                await task_executor.do_handle_task(db, task)
            assert not parser.called and not inserted.called
            assert await task_executor.get_storage_binary(bucket, "empty.txt") == b""
            assert not await task_executor._persist_pdf_outline_from_storage(db, doc_id, "source.pdf")
        with env["sessions"]() as db:
            persisted = db.get(Task, task_id)
            document = db.get(Document, doc_id)
            assert persisted.progress == -1 and "Source file not found" in persisted.progress_msg
            assert bucket not in persisted.progress_msg and "missing.txt" not in persisted.progress_msg
            assert document.chunk_num == document.token_num == 0
            assert document.progress == -1 and document.run == TaskStatus.FAIL.value
            assert document.progress_msg == persisted.progress_msg
        assert storage.get_bytes(bucket, "missing.txt") is None
        assert storage.get_bytes(bucket, "sibling.txt") == b"preserve sibling"
        assert {item.object_name for item in storage.conn.list_objects(bucket)} == {"empty.txt", "sibling.txt"}
    finally:
        for obj in storage.conn.list_objects(bucket):
            storage.conn.remove_object(bucket, obj.object_name)
        storage.conn.remove_bucket(bucket)
        assert not storage.conn.bucket_exists(bucket)
        manifest["absent"] = True
        manifest_path.write_text(json.dumps(manifest))


async def test_webhook_http_releases_request_db_before_task_owned_sql_write(source_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from api import apps

    env = source_env
    started, proceed, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    canvas_id = uuid4().hex
    env["canvas_ids"].append(canvas_id)
    dsl = {"components": {"begin": {"obj": {"component_name": "Begin", "params": {"mode": "Webhook", "execution_mode": "Immediately", "security": {"auth_type": "none", "allow_anonymous": True}}}}}}
    with env["sessions"]() as db:
        db.add(UserCanvas(id=canvas_id, user_id=env["owners"][0], title="Before", canvas_type="Marketing", dsl=dsl))
        db.commit()

    def initialize(self: Canvas, *args: Any, task_id: str, **kwargs: Any) -> None:
        # The webhook registers this task before it runs the graph, and reads the error afterwards.
        self.task_id, self.error = task_id, ""

    monkeypatch.setattr(Canvas, "__init__", initialize)
    monkeypatch.setattr(Canvas, "__str__", lambda self: json.dumps({"executed": True}))

    async def run(self: Canvas, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        started.set()
        try:
            await proceed.wait()
            yield {"event": "done"}
        finally:
            closed.set()

    monkeypatch.setattr(Canvas, "run", run)
    try:
        before = len(env["closed_sessions"])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=apps.app), base_url="http://scratch") as client:
            response = await client.post(f"/api/v1/agents/{canvas_id}/webhook", json={})
            assert response.status_code == 200 and response.json() is None, response.text
            # A background run that fails before the graph starts never sets this event.
            async with asyncio.timeout(30):
                await started.wait()
            assert len(env["closed_sessions"]) > before
            # A later edit must survive background completion; only runtime DSL
            # belongs to this task, not the request's stale ORM snapshot.
            with env["sessions"]() as db:
                db.execute(sa.update(UserCanvas).where(UserCanvas.id == canvas_id).values(title="Concurrent edit", canvas_type="Finance"))
                db.commit()
            tasks = list(agent_background_tasks._tasks)
            assert len(tasks) == 1
            proceed.set()
            await asyncio.gather(*tasks)
            assert closed.is_set() and not agent_background_tasks._tasks
            with env["sessions"]() as db:
                saved = db.get(UserCanvas, canvas_id)
                assert saved.dsl == {"executed": True}
                assert (saved.title, saved.canvas_type) == ("Concurrent edit", "Finance")
    finally:
        await agent_background_tasks.stop_agent_tasks()


def test_webhook_denies_implicit_access_and_restricts_test_traces(source_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, evidence: Path) -> None:
    env = source_env
    agent_id = uuid4().hex
    env["canvas_ids"].append(agent_id)
    url = f"/api/v1/agents/{agent_id}/webhook"
    client = env["client"]
    client.headers.pop("Authorization")
    owner = {"Authorization": f"Bearer {env['tokens'][0]}"}
    peer = {"Authorization": f"Bearer {env['tokens'][1]}"}
    calls: list[dict[str, Any]] = []

    def configure(security: dict[str, Any] | None, **fields: Any) -> None:
        dsl = message_dsl("hook")
        params = dsl["components"]["begin"]["obj"]["params"]
        params.update(mode="Webhook", execution_mode="Streaming", **fields)
        if security is not None:
            params["security"] = security
        with env["sessions"]() as db:
            db.merge(UserCanvas(id=agent_id, user_id=env["owners"][0], title="Guarded hook", dsl=dsl))
            db.commit()

    async def run(self: Canvas, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        calls.append(kwargs["webhook_payload"]["input"])
        node = {"component_id": "Message:answer", "component_name": "Status", "component_type": "Message"}
        yield {"event": "node_started", "message_id": "reply", "data": {**node, "inputs": {"private": object()}}}
        yield {"event": "message", "data": {"content": "verified"}}
        yield {"event": "node_finished", "message_id": "reply", "data": {**node, "outputs": {"private": float("nan")}}}
        yield {"event": "workflow_finished", "data": {}}

    monkeypatch.setattr(Canvas, "run", run)
    denials: set[str] = set()
    for policy in (None, {}, {"auth_type": "none"}, {"allow_anonymous": "false"}, {"auth_type": "token", "token": {"token_header": "X-Hook"}}):
        configure(policy)
        response = client.post(url, json={})
        assert response.json()["retcode"] == 400, response.text
        if (policy or {}).get("auth_type", "none") == "none":
            denials.add(response.json()["retmsg"])
        else:
            assert response.json()["retmsg"] == "invalid token authentication"
    assert denials == {"webhook security is required. Set allow_anonymous to true to permit unauthenticated webhooks"}
    assert not calls
    configure({"auth_type": "none", "allow_anonymous": "YES"})
    assert client.post(url + "/test", json={}).status_code == 401
    assert client.post(url + "/test", json={}, headers=peer).json()["retcode"] == 103
    assert client.get(url + "/logs").status_code == 401
    assert client.get(url + "/logs", headers=peer).json()["retcode"] == 103
    assert not calls
    response = client.post(url, json={"number": 42})
    assert response.json()["success"] is True and calls[0]["body"] == {"number": 42}
    assert 0 < REDIS_CONN.REDIS.ttl(f"rl:tb:{agent_id}") <= 120
    assert not REDIS_CONN.get(f"webhook-trace-{agent_id}-logs")

    configure({"auth_type": "basic", "basic_auth": {"username": "u", "password": "p"}})
    assert client.post(url + "/test", json={}, headers=owner).json()["retcode"] == 400
    denied = client.post(url + "/test", json={}, headers={**owner, "X-Webhook-Authorization": "Basic dTpx"}).json()
    assert denied["retcode"] == 400 and denied["retmsg"] == "invalid basic auth credentials"
    assert len(calls) == 1
    response = client.post(url + "/test", json={}, headers={**owner, "X-Webhook-Authorization": "Basic dTpw", "X-Public": "ok", "Cookie": "secret"})
    assert response.json()["success"] is True, response.text
    assert len(calls) == 2 and calls[-1]["headers"]["x-public"] == "ok"
    assert not {"authorization", "x-webhook-authorization", "cookie"}.intersection(calls[-1]["headers"])
    first = client.get(url + "/logs", params={"since_ts": 0}, headers=owner).json()["data"]
    assert first["webhook_id"]
    trace = client.get(url + "/logs", params={"since_ts": first["next_since_ts"], "webhook_id": first["webhook_id"]}, headers=owner).json()["data"]
    assert trace["finished"] and trace["events"][-1]["success"] is True
    nodes = [event for event in trace["events"] if event["event"].startswith("node_")]
    assert [event["event"] for event in nodes] == ["node_started", "node_finished"]
    assert all(event["data"] == {"component_id": "Message:answer", "component_name": "Status", "component_type": "Message"} for event in nodes)
    assert all(event["message_id"] == "reply" and event["run_id"] and event["task_id"] == event["session_id"] for event in nodes)
    assert client.get(url + "/logs", params={"since_ts": 0}, headers=peer).json()["retcode"] == 103

    configure({"auth_type": "none", "allow_anonymous": True, "max_body_size": "1KB"})
    response = client.post(url, content=iter([b"x" * 900, b"x" * 200]))
    assert response.json()["retcode"] == 400 and "too large" in response.json()["retmsg"]
    assert len(calls) == 2
    configure({"auth_type": "token", "token": {"token_header": "X-Hook", "token_value": "checked"}}, schema={"body": {"properties": {"file": {"type": "file"}}, "required": ["file"]}})
    storage = MultiRAGMinio()
    storage.bucket, storage.prefix_path = f"webhook-{uuid4().hex}", ""
    manifest = evidence / "webhook-attachments.json"
    manifest.write_text(json.dumps({"bucket": storage.bucket, "agent": agent_id}))
    monkeypatch.setitem(vars(task_executor.settings), "STORAGE_IMPL", storage)
    storage.conn.make_bucket(storage.bucket)
    try:
        files = {"file": ("notes.txt", b"Uploaded note", "text/plain")}
        assert client.post(url, files=files).json()["retcode"] == 400
        assert len(calls) == 2 and not list(storage.conn.list_objects(storage.bucket, recursive=True))
        response = client.post(url, files=files, headers={"X-Hook": "checked"})
        assert response.json()["success"] is True, response.text
        assert len(calls) == 3 and "Uploaded note" in calls[-1]["body"]["file"][0]
        assert "x-hook" not in calls[-1]["headers"]
        assert not list(storage.conn.list_objects(storage.bucket, recursive=True))
    finally:
        for obj in storage.conn.list_objects(storage.bucket, recursive=True):
            storage.conn.remove_object(storage.bucket, obj.object_name)
        storage.conn.remove_bucket(storage.bucket)
        assert not storage.conn.bucket_exists(storage.bucket)
        manifest.write_text(json.dumps({"bucket": storage.bucket, "agent": agent_id, "absent": True}))


@pytest.mark.parametrize("category", ["agent_canvas", "dataflow_canvas"])
def test_agent_copy_is_a_private_unpublished_definition(source_env: dict[str, Any], category: str) -> None:
    env = source_env
    client = env["client"]
    path = "/api/v1/agents"
    source = {"title": "Original", "dsl": message_dsl("hello"), "permission": "team", "release": True, "canvas_category": category, "canvas_type": "Marketing", "description": "Notes"}
    original = client.post(path, json=source).json()["data"]
    env["canvas_ids"].append(original["id"])
    detail = client.get(f"{path}/{original['id']}").json()["data"]
    assert detail["user_id"] == env["owners"][0] and detail["release"] is True
    payload = {key: detail[key] for key in ("dsl", "canvas_category", "canvas_type", "avatar", "description")}
    payload.update(title="Original copy", permission="me")
    result = client.post(path, json=payload).json()
    assert result["retcode"] == 0 and result["data"]["release"] is False and result["data"]["permission"] == "me"
    copy_id = result["data"]["id"]
    env["canvas_ids"].append(copy_id)
    assert copy_id != original["id"] and result["data"]["canvas_category"] == category
    assert client.post(path, json=payload).json()["retcode"] != 0
    assert client.get(f"{path}/{copy_id}", headers={"Authorization": f"Bearer {env['tokens'][1]}"}).json()["retcode"] != 0
    with env["sessions"]() as db:
        original_row = db.get(UserCanvas, original["id"])
        copy_row = db.get(UserCanvas, copy_id)
        assert (original_row.title, original_row.permission, original_row.release) == ("Original", "team", True)
        assert (copy_row.title, copy_row.permission, copy_row.release) == ("Original copy", "me", False)
        assert (copy_row.canvas_type, copy_row.description, copy_row.dsl) == ("Marketing", "Notes", original_row.dsl)
        assert db.scalar(sa.select(sa.func.count()).select_from(UserCanvas).where(UserCanvas.user_id == env["owners"][0])) == 2


def test_canvas_type_filters_visible_rows_before_count_and_pagination(source_env: dict[str, Any]) -> None:
    owner, team, other = source_env["owners"]
    client = source_env["client"]
    with source_env["sessions"]() as db:
        db.add(UserTenant(id=uuid4().hex, tenant_id=team, user_id=owner, role="normal", invited_by=team))
        for title, author, permission, label, category in [
            ("A", owner, "me", "Finance", "agent_canvas"),
            ("B", team, "team", "Finance", "agent_canvas"),
            ("C", team, "me", "Finance", "agent_canvas"),
            ("D", other, "team", "Finance", "agent_canvas"),
            ("E", owner, "me", "Finance", "dataflow_canvas"),
            ("F", owner, "me", "Finance review", "agent_canvas"),
        ]:
            identifier = uuid4().hex
            source_env["canvas_ids"].append(identifier)
            db.add(UserCanvas(id=identifier, title=title, user_id=author, permission=permission, canvas_type=label, canvas_category=category, tags="Q4", dsl={}))
        db.commit()

    def query(**filters: Any) -> tuple[int, list[str]]:
        params = {"canvas_category": "agent_canvas", "canvas_type": "Finance", "orderby": "title", "desc": "false", **filters}
        result = client.get("/api/v1/agents", params=params).json()
        assert result["retcode"] == 0, result
        rows = result["data"]["canvas"]
        assert all(not params["canvas_type"] or row["canvas_type"] == params["canvas_type"] for row in rows)
        return result["data"]["total"], [row["title"] for row in rows]

    from api.db.services.canvas_service import UserCanvasService

    # The unfiltered collection includes ingestion pipelines, but still applies
    # the tenant and sharing predicates before counting or paging.
    unfiltered = client.get("/api/v1/agents", params={"canvas_type": "Finance", "orderby": "title", "desc": "false"}).json()
    assert unfiltered["retcode"] == 0 and unfiltered["data"]["total"] == 3
    assert [row["title"] for row in unfiltered["data"]["canvas"]] == ["A", "B", "E"]
    assert query(canvas_category="", page=3, page_size=1) == (3, ["E"])
    with source_env["sessions"]() as db:
        assert [row["title"] for row in UserCanvasService.get_list(db, owner, 1, 10, "title", False, None, None)] == ["A", "E", "F"]
        assert [row["title"] for row in UserCanvasService.get_list(db, owner, 1, 10, "title", False, None, None, "dataflow_canvas")] == ["E"]

    assert query(page=2, page_size=1) == (2, ["B"])
    assert query(owner_ids=team, tags="Q4") == (1, ["B"])
    assert query(owner_ids=team, keywords="A") == (0, [])
    assert query(canvas_category="dataflow_canvas") == (1, ["E"])
    assert query(canvas_type="Fin") == (0, [])
    assert query(canvas_type="") == (3, ["A", "B", "F"])
    assert client.get("/api/v1/agents", params={"canvas_type": "Finance", "owner_ids": other}).json()["retcode"] != 0

    # A title and tags shared by all four principals must not widen a selection.
    with source_env["sessions"]() as db:
        db.execute(sa.update(UserCanvas).where(UserCanvas.id.in_(source_env["canvas_ids"]), UserCanvas.title.in_(list("ABCD"))).values(title="Quarter " + UserCanvas.title))
        db.commit()
    common = {"keywords": "Quarter", "tags": "Q4"}
    assert query(**common) == (2, ["Quarter A", "Quarter B"])
    assert query(**common, owner_ids=team) == (1, ["Quarter B"])
    assert query(**common, owner_ids=owner) == (1, ["Quarter A"])
    # An explicit owner filter must still page the authorized results in title order.
    selected = f"{team},{owner}"
    assert query(**common, owner_ids=selected) == (2, ["Quarter A", "Quarter B"])
    assert query(**common, owner_ids=selected, page=1, page_size=1) == (2, ["Quarter A"])
    assert query(**common, owner_ids=selected, page=2, page_size=1) == (2, ["Quarter B"])
    assert query(**common, owner_ids=selected, page=3, page_size=1) == (2, [])
    assert query(**common, owner_ids="", page=2, page_size=1) == (2, ["Quarter B"])
    assert client.get("/api/v1/agents", params={**common, "owner_ids": f"{owner},{other}"}).json()["retcode"] != 0
    with source_env["sessions"]() as db:
        db.execute(sa.update(UserTenant).where(UserTenant.tenant_id == team, UserTenant.user_id == owner).values(status="0"))
        db.commit()
    assert query(**common) == (1, ["Quarter A"])
    assert client.get("/api/v1/agents", params={**common, "owner_ids": selected}).json()["retcode"] != 0
    assert client.get("/api/v1/agents", params={**common, "owner_ids": team}).json()["retcode"] != 0
