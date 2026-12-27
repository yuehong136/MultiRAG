"""Registered Agent file HTTP with real identities, scratch SQL and owned bytes."""

import asyncio
import base64
import copy
import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import requests
import sqlalchemy as sa
from PIL import Image
from sqlalchemy.orm import Session

from api.db.db_models import API4Conversation, APIToken, Tenant, User, UserCanvas, UserTenant
from api.db.services.file_service import FileService
from common import resources, settings
from common.bootstrap import ensure_initialized
from core.utils.encrypted_storage import EncryptedStorageWrapper
from tests.support.agent_update_release import message_dsl
from tests.support.agent_update_release import release_api as release_api


@pytest.fixture
def agent_files(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[dict[str, Any]]:
    env = release_api
    owners = env["owners"]
    agents = {name: uuid4().hex for name in ["private", "team", "foreign"]}
    beta = {name: "agent-files-" + uuid4().hex for name in ["owner", "foreign", "duplicate", "orphan", "collision"]}
    token_ids = []
    record = {"database": env["engine"].url.database, "owners": owners, "agents": agents, "base": env["base"], "bucket": "agent-files-" + uuid4().hex, "pid": os.getpid()}
    evidence = Path(os.environ.get("MULTIRAG_D_EVIDENCE_DIR", str(tmp_path)))
    evidence.mkdir(parents=True, exist_ok=True)
    record_path = evidence / f"{agents['private']}.resources.json"

    def save() -> None:
        record_path.write_text(json.dumps(record, indent=2))

    # A provider-only fixture may have imported the application without storage.
    ensure_initialized()
    source = settings.STORAGE_IMPL
    storage = copy.copy(source)
    adapter = copy.copy(source.storage_impl) if isinstance(source, EncryptedStorageWrapper) else storage
    if isinstance(source, EncryptedStorageWrapper):
        storage.storage_impl = adapter
    adapter.bucket, adapter.prefix_path = record["bucket"], ""
    client = adapter.conn
    monkeypatch.setitem(resources._state, "storage", storage)
    io: list[str] = []
    writes: list[str] = []
    object_calls: list[tuple[str, tuple[Any, ...]]] = []

    def sql_write(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool) -> None:
        if statement.lstrip().split(maxsplit=1)[0].lower() in {"insert", "update", "delete"}:
            writes.append(statement.split(maxsplit=1)[0].lower())

    for method in ["get", "put", "rm", "obj_exist"]:
        original = getattr(storage, method)

        def observed(*args: Any, _original: Any = original, _method: str = method, **kwargs: Any) -> Any:
            io.append(_method)
            object_calls.append((_method, args))
            return _original(*args, **kwargs)

        monkeypatch.setattr(storage, method, observed)
    with ExitStack() as cleanup:
        cleanup.callback(save)

        def remove_rows() -> None:
            with Session(env["engine"]) as db:
                db.execute(sa.delete(APIToken).where(APIToken.token.in_(token_ids)))
                db.commit()
            with env["engine"].connect() as db:
                assert db.scalar(sa.select(sa.func.count()).select_from(APIToken).where(APIToken.token.in_(token_ids))) == 0
            record["tokens_removed"] = True

        def remove_bucket() -> None:
            if client.bucket_exists(record["bucket"]):
                for item in client.list_objects(record["bucket"], recursive=True):
                    client.remove_object(record["bucket"], item.object_name)
                client.remove_bucket(record["bucket"])
            assert not client.bucket_exists(record["bucket"])
            record["bucket_removed"] = True

        cleanup.callback(remove_rows)
        cleanup.callback(remove_bucket)
        save()
        client.make_bucket(record["bucket"])
        with Session(env["engine"]) as db:
            for name, agent_id in agents.items():
                db.add(UserCanvas(id=agent_id, user_id=owners[1] if name == "foreign" else owners[0], title=name, permission="team" if name == "team" else "me", dsl=message_dsl("file run")))
            db.add(UserTenant(id=uuid4().hex, user_id=owners[1], tenant_id=owners[0], role="normal", status="1", invited_by=owners[0]))
            for name, owner in [("owner", owners[0]), ("foreign", owners[1]), ("duplicate", owners[0]), ("duplicate", owners[1]), ("orphan", uuid4().hex), ("collision", owners[0])]:
                token = beta[name] if name == "collision" else "agent-key-" + uuid4().hex
                token_ids.append(token)
                db.add(APIToken(tenant_id=owner, token=token, beta=beta[name], name="agent-file-test"))
            db.commit()
        sa.event.listen(sa.engine.Engine, "before_cursor_execute", sql_write)
        cleanup.callback(sa.event.remove, sa.engine.Engine, "before_cursor_execute", sql_write)
        yield dict(
            env, agents=agents, beta=beta, bucket=record["bucket"], storage=storage, object_client=client, io=io, object_calls=object_calls, writes=writes, record=record, record_path=record_path
        )


def snapshot(env: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
    sql = []
    with env["engine"].connect() as db:
        for model in [UserCanvas, API4Conversation, APIToken, UserTenant, Tenant, User]:
            rows = [dict(row._mapping) for row in db.execute(sa.select(model.__table__))]
            sql.append(hashlib.sha256(json.dumps(sorted(rows, key=str), default=str, sort_keys=True).encode()).hexdigest())
    objects = {}
    for item in env["object_client"].list_objects(env["bucket"], recursive=True):
        response = env["object_client"].get_object(env["bucket"], item.object_name)
        try:
            objects[item.object_name] = hashlib.sha256(response.read()).hexdigest()
        finally:
            response.close()
            response.release_conn()
    return sql, objects


def upload(env: dict[str, Any], *, agent: str = "private", credential: str | None = None, **kwargs: Any) -> requests.Response:
    return requests.post(
        f"{env['base']}/api/v1/agents/{env['agents'].get(agent, agent)}/upload",
        headers={"Authorization": credential} if credential is not None else {},
        timeout=30,
        **(kwargs or {"files": {"file": ("one.txt", b"one", "text/plain")}}),
    )


def test_auth_matrix_denies_before_file_network_write_or_runtime(agent_files: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = agent_files
    crawls: list[str] = []

    def denied_crawl(url: str) -> Any:
        crawls.append(url)
        raise AssertionError("Denied request reached outbound crawl")

    monkeypatch.setattr(FileService, "_resolve_safe_crawl_url", denied_crawl)
    before = snapshot(env)
    task_count = len(env["task_ids"])
    env["io"].clear()
    env["writes"].clear()
    for credential in [
        None,
        "Bearer",
        "Basic invalid",
        "Bearer invalid extra",
        "Bearer invalid",
        f"Bearer {env['beta']['duplicate']}",
        f"Bearer {env['beta']['orphan']}",
        f"Bearer {env['beta']['collision']}",
        f"Bearer {env['beta']['foreign']}",
    ]:
        response = upload(env, credential=credential, params={"url": "http://169.254.169.254/latest", "created_by": env["owners"][0], "user_id": env["owners"][0]})
        assert response.status_code in {200, 401}
        body = response.json()
        assert body.get("retcode", body.get("code")) != 0
    for agent, credential in [("private", env["jwts"][1]), ("foreign", env["jwts"][0]), ("missing", env["jwts"][0]), ("foreign", env["beta"]["owner"])]:
        response = upload(env, agent=agent, credential=f"Bearer {credential}")
        assert response.json().get("retcode", response.json().get("code")) != 0
    # Multiple Authorization fields must not select whichever credential happens
    # to be returned first by Headers.get().
    import httpx

    response = httpx.post(
        f"{env['base']}/api/v1/agents/{env['agents']['private']}/upload",
        headers=[("Authorization", f"Bearer {env['jwts'][0]}"), ("Authorization", f"Bearer {env['beta']['owner']}")],
        files={"file": ("bad.txt", b"bad")},
    )
    assert response.json().get("code") != 0
    assert not env["io"] and not env["writes"] and not crawls
    assert len(env["task_ids"]) == task_count and snapshot(env) == before


def test_active_owner_team_api_and_beta_write_authenticated_namespaces(agent_files: dict[str, Any]) -> None:
    env = agent_files
    for agent, credential, owner in [
        ("private", env["jwts"][0], env["owners"][0]),
        ("team", env["jwts"][1], env["owners"][1]),
        ("team", env["keys"][1], env["owners"][1]),
        ("private", env["beta"]["owner"], env["owners"][0]),
    ]:
        response = upload(
            env,
            agent=agent,
            credential=f"Bearer {credential}",
            params={"created_by": "forged", "user_id": "forged"},
            files=[("file", ("first.txt", b"first", "text/plain")), ("file", ("second.txt", b"second", "text/plain"))],
        )
        assert response.status_code == 200 and response.json()["retcode"] == 0
        descriptors = response.json()["data"]
        assert [d["name"] for d in descriptors] == ["first.txt", "second.txt"]
        assert all(d["created_by"] == owner for d in descriptors)
        assert asyncio.run(FileService.resolve_runtime_uploads(owner, [d["id"] for d in descriptors])) == descriptors
        for descriptor, content in zip(descriptors, [b"first", b"second"], strict=True):
            response = env["object_client"].get_object(env["bucket"], f"{owner}-downloads/{descriptor['id']}")
            try:
                assert response.read() == content
            finally:
                response.close()
                response.release_conn()


@pytest.mark.parametrize(("role", "status", "allowed"), [("admin", "1", True), ("normal", "0", False), ("admin", "0", False), ("invite", "1", False)])
def test_team_membership_boundary(agent_files: dict[str, Any], role: str, status: str, allowed: bool) -> None:
    env = agent_files
    with Session(env["engine"]) as db:
        db.execute(sa.update(UserTenant).where(UserTenant.tenant_id == env["owners"][0], UserTenant.user_id == env["owners"][1]).values(role=role, status=status))
        db.commit()
    before = snapshot(env)
    env["io"].clear()
    env["writes"].clear()
    response = upload(env, agent="team", credential=f"Bearer {env['jwts'][1]}")
    assert (response.json()["retcode"] == 0) is allowed
    if not allowed:
        assert not env["io"] and not env["writes"] and snapshot(env) == before


def test_inactive_beta_tenant_denied_without_object_io(agent_files: dict[str, Any]) -> None:
    env = agent_files
    with Session(env["engine"]) as db:
        db.execute(sa.update(Tenant).where(Tenant.id == env["owners"][0]).values(status="0"))
        db.commit()
    before = snapshot(env)
    env["io"].clear()
    env["writes"].clear()
    response = upload(env, credential=f"Bearer {env['beta']['owner']}")
    assert response.json().get("retcode", response.json().get("code")) != 0
    assert not env["io"] and not env["writes"] and snapshot(env) == before


def test_download_uses_identity_and_uploaded_descriptor_not_created_by(agent_files: dict[str, Any]) -> None:
    env = agent_files
    descriptor = upload(env, credential=f"Bearer {env['jwts'][0]}").json()["data"]
    endpoint = f"{env['base']}/api/v1/agents/download"
    for credential in [env["jwts"][0], env["keys"][0]]:
        response = requests.get(endpoint, params={"id": descriptor["id"], "created_by": "forged"}, headers={"Authorization": f"Bearer {credential}"}, timeout=30)
        assert response.status_code == 200 and response.content == b"one"
        assert response.headers["X-Content-Type-Options"] == "nosniff" and response.headers["Cache-Control"] == "no-store"
    env["io"].clear()
    for credential in [None, "Bearer invalid", f"Bearer {env['beta']['owner']}"]:
        response = requests.get(endpoint, params={"id": descriptor["id"], "created_by": descriptor["created_by"]}, headers={"Authorization": credential} if credential else {}, timeout=30)
        assert response.status_code != 200 or response.json().get("code", response.json().get("retcode")) != 0
    assert not env["io"]
    response = requests.get(endpoint, params={"id": descriptor["id"], "created_by": descriptor["created_by"]}, headers={"Authorization": f"Bearer {env['jwts'][1]}"}, timeout=30)
    assert response.status_code == 404
    paths = requests.get(f"{env['base']}/openapi.json", timeout=30).json()["paths"]
    assert "created_by" not in {p["name"] for p in paths["/api/v1/agents/download"]["get"]["parameters"]}


def test_real_postgres_probe_closes_connections_and_private_policy_rejects(agent_files: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.apps.services import agent_db_probe

    env = agent_files
    # Concurrent ingestion cases can leave idle connections in the session-wide
    # scratch pool. Drain it before the probe, never after a connection attempt.
    env["engine"].dispose()
    target = env["engine"].url
    payload = {"db_type": "postgres", "database": target.database, "username": target.username, "host": "127.0.0.1", "port": target.port or 5432, "password": target.password}
    endpoint = f"{env['base']}/api/v1/agents/test_db_connection"
    response = env["client"].post(endpoint, json=payload, timeout=30)
    assert response.json()["retcode"] != 0 and "public" in response.json()["retmsg"]
    # Controlled transport boundary for the positive lifecycle test only.
    # Production validation above remains real; no private-host config bypass.
    with monkeypatch.context() as patch:
        patch.setattr(agent_db_probe, "assert_host_is_safe", lambda _: target.host)
        for _ in range(3):
            response = env["client"].post(endpoint, json=payload, timeout=30)
            assert response.status_code == 200 and response.json()["retcode"] == 0
        bad = dict(payload, password="unique-secret-never-render")
        response = env["client"].post(endpoint, json=bad, timeout=30)
        assert response.json()["retcode"] != 0 and "unique-secret-never-render" not in response.text
    with env["engine"].connect() as db:
        count = db.scalar(sa.text("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND application_name=''"))
        assert count == 0
    env["record"]["probe_connections_remaining"] = count


def test_uploaded_files_run_with_server_metadata_and_session_path_binding(agent_files: dict[str, Any]) -> None:
    env = agent_files
    descriptor = upload(env, credential=f"Bearer {env['beta']['owner']}").json()["data"]
    forged = {**descriptor, "created_by": env["owners"][1], "name": "forged.pdf", "mime_type": "image/png"}
    payload = {"query": "read upload", "files": [forged], "inputs": {"document": {"type": "file", "value": [forged]}}, "stream": False, "user_id": "external-display-user"}
    response = requests.post(f"{env['base']}/api/v1/agentbots/{env['agents']['private']}/completions", headers={"Authorization": f"Bearer {env['beta']['owner']}"}, json=payload, timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0
    session_id = response.json()["data"]["session_id"]
    with Session(env["engine"]) as db:
        session = db.get(API4Conversation, session_id)
        assert session is not None and session.dialog_id == env["agents"]["private"] and session.source == "agent"
        assert session.user_id == "external-display-user"
        assert session.message[0]["files"] == [descriptor]
    before = snapshot(env)
    env["io"].clear()
    env["writes"].clear()
    tasks = len(env["task_ids"])
    # Cross-agent session IDs and foreign beta replay are rejected before any
    # file storage IO, SQL writes, runtime creation or scheduling.
    for agent, token in [("team", "owner"), ("private", "foreign")]:
        response = requests.post(
            f"{env['base']}/api/v1/agentbots/{env['agents'][agent]}/completions", headers={"Authorization": f"Bearer {env['beta'][token]}"}, json={**payload, "session_id": session_id}, timeout=30
        )
        assert response.json()["code"] != 0
    assert not env["io"] and not env["writes"] and snapshot(env) == before and len(env["task_ids"]) == tasks
    # A valid owner resume still uses the original path/session relationship.
    response = requests.post(
        f"{env['base']}/api/v1/agentbots/{env['agents']['private']}/completions", headers={"Authorization": f"Bearer {env['beta']['owner']}"}, json={**payload, "session_id": session_id}, timeout=30
    )
    assert response.json()["code"] == 0 and response.json()["data"]["session_id"] == session_id
    # The debug path consumes the same server-written descriptor, even when a
    # caller supplies forged metadata in the run request.
    response = env["client"].post(f"{env['base']}/api/v1/agents/chat/completions", json={"agent_id": env["agents"]["private"], **payload}, timeout=30)
    assert response.status_code == 200 and '"event": "error"' not in response.text
    assert response.json()["retcode"] == 0 and response.json()["data"]["data"]["content"] == "file run"


def test_share_token_reads_only_the_images_its_own_session_made(agent_files: dict[str, Any]) -> None:
    """A viewer of a shared Agent sees what a tool made in the session they opened, and nothing else the owner has."""
    env = agent_files
    owner, agent, base = env["owners"][0], env["agents"]["private"], env["base"]
    token = {"Authorization": f"Bearer {env['beta']['owner']}"}
    stream = BytesIO()
    Image.new("RGB", (3, 2), "teal").save(stream, format="PNG")
    image = stream.getvalue()
    # Two viewers open the same shared Agent: each run starts a session of its own.
    opened = [requests.post(f"{base}/api/v1/agentbots/{agent}/completions", headers=token, json={"query": "hello", "stream": False}, timeout=30).json() for _ in range(2)]
    assert all(body["code"] == 0 for body in opened)
    mine, theirs = (body["data"]["session_id"] for body in opened)

    def made(session_id: str, **origin: Any) -> str:
        return FileService.store_runtime_file(owner, "image-1.png", image, "image/png", {"agent_id": agent, "session_id": session_id, "has_principal": False, **origin})["id"]

    def read(file_id: str, *, session_id: str = mine, agent_id: str = agent, headers: dict[str, str] | None = token) -> requests.Response:
        return requests.get(f"{base}/api/v1/agentbots/{agent_id}/sessions/{session_id}/images/{file_id}", headers=headers or {}, timeout=30)

    shown = made(mine)
    # A time-based ID would tell a viewer roughly what another viewer's image is called.
    assert len(shown) == 32 and shown[12] == "4"
    response = read(shown)
    assert response.status_code == 200 and response.content == image and response.headers["Content-Type"] == "image/png"
    assert response.headers["X-Content-Type-Options"] == "nosniff" and response.headers["Cache-Control"] == "no-store"

    unavailable = {"code": 102, "message": "Image is unavailable.", "data": None}
    others = {
        "another viewer's session": made(theirs),
        "another Agent of the owner": made(mine, agent_id=env["agents"]["team"]),
        "the owner's own signed-in session": made(mine, has_principal=True),
        "a file somebody attached": FileService.store_runtime_file(owner, "photo.png", image, "image/png")["id"],
        "nothing at all": uuid4().hex,
    }
    for what, file_id in others.items():
        response = read(file_id)
        assert (response.status_code, response.json()) == (404, unavailable), what
    # The session and the Agent in the path are what is checked, not only the file.
    for what, response in {
        "through another session": read(shown, session_id=theirs),
        "through a session that does not exist": read(shown, session_id=uuid4().hex),
        "through another Agent": read(shown, agent_id=env["agents"]["team"]),
        "with another tenant's share token": read(shown, headers={"Authorization": f"Bearer {env['beta']['foreign']}"}),
    }.items():
        assert (response.status_code, response.json()) == (404, unavailable), what
    assert read(others["another viewer's session"], session_id=theirs).content == image

    unauthorized = {"code": 401, "message": "Unauthorized", "data": None}
    for headers in [None, {"Authorization": "Bearer not-a-share-token"}, {"Authorization": f"Bearer {env['beta']['duplicate']}"}, {"Authorization": f"Bearer {env['beta']['orphan']}"}]:
        response = read(shown, headers=headers)
        assert (response.status_code, response.json()) == (401, unauthorized), headers
        assert response.headers["X-Content-Type-Options"] == "nosniff" and response.headers["Cache-Control"] == "no-store"

    # The signed-in endpoint stays what it was: closed to a share token, open to the owner for all that is theirs.
    signed_in = f"{base}/api/v1/documents/runtime/{{}}/image"
    assert requests.get(signed_in.format(shown), headers=token, timeout=30).status_code == 401
    for file_id in [shown, others["the owner's own signed-in session"], others["a file somebody attached"]]:
        response = requests.get(signed_in.format(file_id), headers={"Authorization": f"Bearer {env['jwts'][0]}"}, timeout=30)
        assert response.status_code == 200 and response.content == image
    assert requests.get(signed_in.format(shown), headers={"Authorization": f"Bearer {env['jwts'][1]}"}, timeout=30).status_code == 404


def test_foreign_uploaded_descriptor_denied_before_run_side_effects(agent_files: dict[str, Any]) -> None:
    env = agent_files
    descriptor = upload(env, agent="foreign", credential=f"Bearer {env['jwts'][1]}").json()["data"]
    before = snapshot(env)
    env["writes"].clear()
    tasks = len(env["task_ids"])
    response = requests.post(
        f"{env['base']}/api/v1/agentbots/{env['agents']['private']}/completions",
        headers={"Authorization": f"Bearer {env['beta']['owner']}"},
        json={"query": "forged", "stream": False, "inputs": {"file": {"type": "file", "value": descriptor}}},
        timeout=30,
    )
    assert response.json()["code"] != 0
    assert snapshot(env) == before and not env["writes"] and len(env["task_ids"]) == tasks


def excel_dsl(ref: str = "{begin@sheet}") -> dict[str, Any]:
    dsl = message_dsl("{Excel:read@markdown}")
    dsl["components"]["begin"]["downstream"] = ["Excel:read"]
    dsl["components"]["Message:answer"]["upstream"] = ["Excel:read"]
    dsl["components"]["Excel:read"] = {
        "obj": {"component_name": "ExcelProcessor", "params": {"input_files": [ref]}},
        "upstream": ["begin"],
        "downstream": ["Message:answer"],
    }
    return dsl


def excel_input_forms(descriptor: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [
        ("{begin@sheet}", {"type": "object", "value": descriptor}),
        ("begin@sheet", {"type": "string", "value": descriptor}),
        ("{begin@sheet}", {"type": "object", "value": {"file_id": descriptor["id"], "created_by": descriptor["created_by"], "filename": "spoof.csv"}}),
        ("{begin@sheet.payload}", {"type": "object", "value": {"payload": descriptor}}),
        ("{begin@sheet.-1}", {"type": "array<object>", "value": [descriptor]}),
        ("{begin@sheet.payload.+0}", {"type": "string", "value": json.dumps({"payload": [descriptor]})}),
        ("{begin@sheet.payload.00}", {"type": "object", "value": {"payload": json.dumps([descriptor])}}),
        ("{begin@sheet}", {"type": "array<object>", "value": [[descriptor]]}),
    ]


def test_untyped_excel_inputs_denied_before_foreign_get_sql_or_runtime(agent_files: dict[str, Any]) -> None:
    env = agent_files
    descriptor = upload(env, agent="foreign", credential=f"Bearer {env['jwts'][1]}", files={"file": ("secret.csv", b"secret\nforeign-marker\n", "text/csv")}).json()["data"]
    for ref, definition in excel_input_forms(descriptor):
        with Session(env["engine"]) as db:
            db.execute(sa.update(UserCanvas).where(UserCanvas.id == env["agents"]["private"]).values(dsl=excel_dsl(ref)))
            db.commit()
        before = snapshot(env)
        tasks = len(env["task_ids"])
        env["writes"].clear()
        env["object_calls"].clear()
        for endpoint, headers, extra in [
            (f"/api/v1/agentbots/{env['agents']['private']}/completions", {"Authorization": f"Bearer {env['beta']['owner']}"}, {}),
            ("/api/v1/agents/chat/completions", {"Authorization": f"Bearer {env['jwts'][0]}"}, {"agent_id": env["agents"]["private"]}),
        ]:
            response = requests.post(f"{env['base']}{endpoint}", headers=headers, json={"inputs": {"sheet": definition}, "stream": False, **extra}, timeout=30)
            assert response.json().get("retcode", response.json().get("code")) != 0, response.text
            assert "foreign-marker" not in response.text
        assert not env["writes"] and len(env["task_ids"]) == tasks and snapshot(env) == before
        assert not [call for call in env["object_calls"] if call[0] == "get"]


def test_excel_consumption_preserves_upload_metadata_forms_and_team_owner(agent_files: dict[str, Any]) -> None:
    from tests.support.agent_update_release import update

    env = agent_files
    own = upload(env, credential=f"Bearer {env['beta']['owner']}", files={"file": ("actual.csv", b"value\nowned-marker\n", "text/csv")}).json()["data"]
    forged = {**own, "created_by": env["owners"][1], "name": "fake.xlsx", "mime_type": "application/pdf"}
    for ref, definition in excel_input_forms(forged):
        with Session(env["engine"]) as db:
            db.execute(sa.update(UserCanvas).where(UserCanvas.id == env["agents"]["private"]).values(dsl=excel_dsl(ref)))
            db.commit()
        response = requests.post(
            f"{env['base']}/api/v1/agentbots/{env['agents']['private']}/completions",
            headers={"Authorization": f"Bearer {env['beta']['owner']}"},
            json={"inputs": {"sheet": definition}, "stream": False},
            timeout=30,
        )
        assert response.json()["code"] == 0 and "owned-marker" in response.text, response.text
    response = env["client"].post(f"{env['base']}/api/v1/agents/chat/completions", json={"agent_id": env["agents"]["private"], "inputs": {"sheet": definition}, "stream": False}, timeout=30)
    assert response.json()["retcode"] == 0 and "owned-marker" in response.text, response.text
    member = upload(env, agent="team", credential=f"Bearer {env['jwts'][1]}", files={"file": ("member.csv", b"value\nmember-marker\n", "text/csv")}).json()["data"]
    update(env, env["agents"]["team"], {"dsl": excel_dsl(), "release": True})
    for definition in [{"type": "object", "value": {**member, "created_by": env["owners"][0]}}, {"type": "object", "value": {"id": member["id"]}}]:
        response = requests.post(
            f"{env['base']}/api/v1/agents/chat/completions",
            headers={"Authorization": f"Bearer {env['jwts'][1]}"},
            json={"agent_id": env["agents"]["team"], "release": True, "inputs": {"sheet": definition}, "stream": False},
            timeout=30,
        )
        assert response.json()["retcode"] == 0 and "member-marker" in response.text, response.text
    assert env["runtime_tenants"][-1] == env["owners"][0]
    before = snapshot(env)
    tasks = len(env["task_ids"])
    env["writes"].clear()
    env["object_calls"].clear()
    response = requests.post(
        f"{env['base']}/api/v1/agents/chat/completions",
        headers={"Authorization": f"Bearer {env['jwts'][1]}"},
        json={"agent_id": env["agents"]["team"], "release": True, "inputs": {"sheet": {"type": "object", "value": own}}, "stream": False},
        timeout=30,
    )
    assert response.json()["retcode"] != 0 and not env["writes"] and len(env["task_ids"]) == tasks and snapshot(env) == before
    assert not [call for call in env["object_calls"] if call[0] == "get"]


def test_preflight_uses_executable_replica_resume_and_fillup_snapshot(agent_files: dict[str, Any]) -> None:
    from api.apps.services.canvas_replica_service import CanvasReplicaService

    env = agent_files
    descriptor = upload(env, agent="foreign", credential=f"Bearer {env['jwts'][1]}").json()["data"]
    dsl = excel_dsl("{UserFillUp:next@sheet.payload.-1}")
    dsl["components"]["UserFillUp:next"] = {"obj": {"component_name": "UserFillUp", "params": {}}, "upstream": ["begin"], "downstream": ["Excel:read"]}
    # Current SQL draft deliberately has no file consumer; executable snapshots
    # come from the authenticated replica or existing session instead.
    CanvasReplicaService.bootstrap(env["agents"]["private"], env["owners"][0], env["owners"][0], dsl)
    session_id = uuid4().hex
    with Session(env["engine"]) as db:
        db.add(API4Conversation(id=session_id, dialog_id=env["agents"]["private"], user_id="display", source="agent", dsl=json.dumps(dsl), message=[]))
        db.commit()
    payload = {"inputs": {"sheet": {"type": "string", "value": json.dumps({"payload": [descriptor]})}}, "stream": False}
    before = snapshot(env)
    tasks = len(env["task_ids"])
    env["object_calls"].clear()
    env["writes"].clear()
    response = env["client"].post(f"{env['base']}/api/v1/agents/chat/completions", json={"agent_id": env["agents"]["private"], **payload}, timeout=30)
    assert response.json()["retcode"] != 0, response.text
    response = requests.post(
        f"{env['base']}/api/v1/agentbots/{env['agents']['private']}/completions", headers={"Authorization": f"Bearer {env['beta']['owner']}"}, json={**payload, "session_id": session_id}, timeout=30
    )
    assert response.json()["code"] != 0, response.text
    assert not env["writes"] and len(env["task_ids"]) == tasks and snapshot(env) == before
    assert not [call for call in env["object_calls"] if call[0] == "get"]


@pytest.mark.parametrize(("parser_id", "ref"), [("one", "sys.file_refs"), ("naive", "sys.file_refs"), ("one", "begin@source")])
def test_pipeline_chunker_consumes_authorized_uploads_in_order(agent_files: dict[str, Any], parser_id: str, ref: str) -> None:
    env = agent_files
    token = f"Bearer {env['beta']['owner']}"
    files = [upload(env, credential=token, files={"file": (name + ".txt", name.encode(), "text/plain")}).json()["data"] for name in ("first", "second")]
    dsl = message_dsl("{PipelineChunker:split@chunks} / {PipelineChunker:split@summary}")
    components = dsl["components"]
    components["begin"]["downstream"] = ["PipelineChunker:split"]
    components["Message:answer"]["upstream"] = ["PipelineChunker:split"]
    components["PipelineChunker:split"] = {
        "obj": {"component_name": "PipelineChunker", "params": {"inputs": ["{" + ref + "}"], "parser_id": parser_id}},
        "upstream": ["begin"],
        "downstream": ["Message:answer"],
    }
    agent_id = env["agents"]["private"]
    with env["engine"].begin() as db:
        assert db.execute(sa.update(UserCanvas).where(UserCanvas.id == agent_id).values(dsl=dsl)).rowcount == 1
    payload = {"query": "split", "files": [{**f, "created_by": env["owners"][1], "name": "forged.pdf"} for f in files], "stream": False}
    if ref == "begin@source":
        payload["inputs"] = {"source": {"type": "file", "value": payload.pop("files")}}
    before = snapshot(env)
    response = env["client"].post(f"{env['base']}/api/v1/agents/chat/completions", json={"agent_id": agent_id, **payload}, timeout=30)
    assert response.status_code == 200 and response.json()["retcode"] == 0
    content = response.json()["data"]["data"]["content"]
    assert content.index("first") < content.index("second") < content.index(f"Parser: {parser_id}")
    assert "Files: 2 | Chunks: 2" in content and "forged" not in content
    assert "first.txt: 1 chunks" in content and "second.txt: 1 chunks" in content
    assert snapshot(env)[1] == before[1]


def test_llm_receives_owned_uploads_once_then_clears_next_turn(agent_files: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.component.llm import LLM

    env = agent_files
    token = f"Bearer {env['beta']['owner']}"
    image = BytesIO()
    Image.new("RGB", (4, 4), color="red").save(image, format="PNG")
    raw = [("first.txt", b"upload one", "text/plain"), ("test.png", image.getvalue(), "image/png"), ("second.txt", b"upload two", "text/plain")]
    files = [upload(env, credential=token, files={"file": entry}).json()["data"] for entry in raw]
    dsl = message_dsl("{LLM:review@content}")
    components = dsl["components"]
    components["begin"]["downstream"] = ["LLM:review"]
    components["Message:answer"]["upstream"] = ["LLM:review"]
    components["LLM:review"] = {
        "obj": {"component_name": "LLM", "params": {"llm_id": "fixture", "sys_prompt": "review", "prompts": [{"role": "user", "content": "{sys.query}"}]}},
        "upstream": ["begin"],
        "downstream": ["Message:answer"],
    }
    agent_id = env["agents"]["private"]
    with env["engine"].begin() as db:
        assert db.execute(sa.update(UserCanvas).where(UserCanvas.id == agent_id).values(dsl=dsl)).rowcount == 1

    prompts: list[tuple[str, list[str]]] = []

    class Model:
        max_length = 4096

        async def async_chat(self, system: str, history: list[dict[str, Any]], conf: dict[str, Any], **kwargs: Any) -> str:
            prompts.append((history[-1]["content"], kwargs.get("images", [])))
            return "received"

        async def aclose(self) -> None:
            pass

    model = Model()
    monkeypatch.setattr(LLM, "_load_chat_model", lambda self: (model, (self._canvas.get_tenant_id(), "fixture", "image2text", {})))
    endpoint = f"{env['base']}/api/v1/agents/chat/completions"
    payload = {"agent_id": agent_id, "stream": False, "query": "inspect", "files": [{**file, "name": "forged.txt", "created_by": env["owners"][1]} for file in files]}
    response = env["client"].post(endpoint, json=payload, timeout=30)
    assert response.status_code == 200 and response.json()["retcode"] == 0, response.text
    [(text, images)] = prompts
    assert text.index("inspect") < text.index("upload one") < text.index("upload two")
    assert text.count("upload one") == 1 and "forged" not in text and "base64," not in text
    assert images == ["data:image/png;base64," + base64.b64encode(image.getvalue()).decode()]
    session_id = response.json()["data"]["session_id"]
    resumed = env["client"].post(endpoint, json={"agent_id": agent_id, "session_id": session_id, "stream": False, "query": "next"}, timeout=30)
    assert resumed.status_code == 200 and resumed.json()["retcode"] == 0, resumed.text
    assert prompts[1:] == [("next", [])]
    with Session(env["engine"]) as db:
        conversation = db.get(API4Conversation, session_id)
        assert conversation is not None and conversation.round == 2 and conversation.message[-1]["content"] == "received"


def test_shared_documents_require_matching_session_and_generation(agent_files: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from agent.component.docs_generator import DocGenerator

    env = agent_files
    agent = env["agents"]["private"]
    headers = {"Authorization": f"Bearer {env['beta']['owner']}"}
    dsl = message_dsl("{DocGenerator:report@download}")
    dsl["components"]["begin"]["downstream"] = ["DocGenerator:report"]
    dsl["components"]["begin"]["obj"]["params"]["prologue"] = "start"
    dsl["components"]["Message:answer"]["upstream"] = ["DocGenerator:report"]
    dsl["components"]["DocGenerator:report"] = {
        "obj": {"component_name": "DocGenerator", "params": {"output_format": "txt", "filename": "Report", "content": "{sys.query}"}},
        "upstream": ["begin"],
        "downstream": ["Message:answer"],
    }
    with Session(env["engine"]) as writer:
        writer.get(UserCanvas, agent).dsl = dsl
        writer.execute(sa.update(APIToken).where(APIToken.beta == env["beta"]["owner"]).values(dialog_id=agent, source="agent"))
        writer.commit()
    monkeypatch.setattr(DocGenerator, "_default_output_directory", str(tmp_path / "generated"))

    from tests.support.agent_update_release import sse_events

    def run(text: str, *, stream: bool = False) -> tuple[str, str]:
        response = requests.post(f"{env['base']}/api/v1/agentbots/{agent}/completions", headers=headers, json={"query": text, "stream": stream}, timeout=45)
        assert response.status_code == 200
        if stream:
            events = sse_events(response.text)
            assert events[-1]["event"] == "message_end"
            assert any(event["event"] == "workflow_finished" for event in events)
            assert all(event["session_id"] == events[0]["session_id"] and event.get("code", 0) == 0 for event in events)
            result = next(event for event in events if event["event"] == "message_end" and event["data"].get("downloads"))
        else:
            assert response.json()["code"] == 0, response.text
            result = response.json()["data"]
        session = result["session_id"]
        files = result["data"]["downloads"]
        assert len(files) == 1 and files[0]["filename"].endswith(".txt")
        assert set(files[0]) <= {"filename", "doc_id", "mime_type", "size", "preview_url"}
        doc = files[0]["doc_id"]
        assert "shared" not in files[0]
        with Session(env["engine"]) as reader:
            row = reader.get(API4Conversation, session)
            assert row.dialog_id == agent and row.source == "agent"
            assert row.message[-1]["downloads"][0]["shared"] is True and row.message[-1]["downloads"][0]["doc_id"] == doc
        return session, doc

    streamed, streamed_doc = run("Streamed document", stream=True)
    first, doc = run("First document")
    assert streamed != first and streamed_doc != doc
    second, other = run("Second document")
    assert first != second and doc != other
    url = f"{env['base']}/api/v1/agents/attachments/{doc}/download"
    legacy = f"{env['base']}/api/v1/agentbots/{agent}/attachments/{doc}"
    params = {"agent_id": agent, "session_id": first, "ext": "txt", "filename": "report.txt"}
    for credential in [env["jwts"][0], env["keys"][0], env["beta"]["owner"]]:
        response = requests.get(url, headers={"Authorization": f"Bearer {credential}"}, params=params, timeout=15)
        assert response.status_code == 200 and b"First document" in response.content
        assert response.headers["Cache-Control"] == "no-store" and response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["Content-Disposition"].startswith("attachment")
    assert requests.get(legacy, headers=headers, params={"session_id": first, "ext": "txt"}, timeout=15).content == response.content
    # A descriptor alone, even if supplied as the content of a message, is
    # not the trusted note a successful generation in this session writes.
    with Session(env["engine"]) as writer:
        row = writer.get(API4Conversation, second)
        row.message = [*row.message, {"role": "assistant", "downloads": [{"doc_id": doc}]}, {"role": "user", "downloads": [{"doc_id": doc, "shared": True}]}]
        writer.commit()
    before = snapshot(env)
    reader = env["storage"].get_bytes
    lookups: list[str] = []

    def observe_get(namespace: str, key: str) -> bytes:
        lookups.append(key)
        return reader(namespace, key)

    monkeypatch.setattr(env["storage"], "get_bytes", observe_get)
    for path, query, status in [
        (url, {}, 401),
        (url, {**params, "session_id": second}, 404),
        (url, {**params, "agent_id": env["agents"]["team"]}, 401),
        (url, {**params, "session_id": uuid4().hex}, 404),
        (url, {**params, "session_id": [first, second]}, 401),
        (url.replace(doc, other), params, 404),
        (url.replace("/download", "/preview"), params, 401),
        (legacy, {}, 404),
        (legacy, {"session_id": second}, 404),
    ]:
        denied = requests.get(path, headers=headers, params=query, timeout=15)
        assert denied.status_code == status
        assert denied.headers["Cache-Control"] == "no-store" and denied.headers["X-Content-Type-Options"] == "nosniff"
    for key in ("duplicate", "orphan", "collision", "foreign"):
        response = requests.get(url, headers={"Authorization": f"Bearer {env['beta'][key]}"}, params=params, timeout=15)
        assert response.status_code in {401, 403}
    assert not lookups and before == snapshot(env)
    with Session(env["engine"]) as writer:
        writer.execute(sa.update(APIToken).where(APIToken.beta == env["beta"]["owner"]).values(beta=None))
        writer.commit()
    assert requests.get(url, headers=headers, params=params, timeout=15).status_code == 401
    assert not lookups
    assert not list((tmp_path / "generated").glob("*"))
