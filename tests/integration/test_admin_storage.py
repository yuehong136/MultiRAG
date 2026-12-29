"""Authenticated admin HTTP and CLI probes on an isolated bucket and database."""

import importlib
import inspect
import json
import socket
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import pytest
import uvicorn
from sqlalchemy import Engine
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from api.db.db_models import get_async_db
from api.utils import health_utils
from common import resources
from core.utils.milvus_conn import MilvusConnection
from core.utils.minio_conn import MultiRAGMinio
from tests.support.resource_journal import ResourceJournal
from tests.support.sandbox_admin import sandbox_admin_runtime as sandbox_admin_runtime


def test_admin_probes_and_scoped_listing(sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    http, headers, _, engine = sandbox_admin_runtime
    async_engine = create_async_engine(engine.url, poolclass=NullPool)

    async def scratch_session() -> AsyncIterator[AsyncSession]:
        async with AsyncSession(async_engine) as db:
            yield db

    app = importlib.import_module("admin_server").create_app()
    app.dependency_overrides.update(http.app.dependency_overrides)
    app.dependency_overrides[get_async_db] = scratch_session
    journal = ResourceJournal("admin-dependencies")
    physical = "admin-" + uuid4().hex
    store = inspect.getclosurevars(MultiRAGMinio).nonlocals["cls"]()
    store.bucket, store.prefix_path = physical, "test"
    monkeypatch.setitem(resources._state, "storage", store)
    monkeypatch.setitem(resources._state, "doc_store", MilvusConnection())
    journal.event("reserve-bucket", bucket=physical)
    store.conn.make_bucket(physical)
    try:
        for name in ("first", "first-other"):
            store.put(name, "dir/" + name, b"marker")
        for route in ("cache", "store", "engine", "queue", "bucket/first/objects"):
            path = "/api/v1/admin/" + route
            for denied in ({}, headers["user"]):
                assert http.get(path, headers=denied).status_code in (401, 403)
            response = http.get(path, headers=headers["admin"])
            assert response.json()["data"] == (["dir/first"] if route.startswith("bucket/") else "SUCCESS"), (route, response.text)
        assert http.get("/api/v1/admin/bucket/first%2Fdir/objects", headers=headers["admin"]).status_code == 404
        monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "admin/client"))
        cli = importlib.import_module("multirag_cli")
        with socket.socket() as listener:
            journal.event("reserve-listener", address=["127.0.0.1", 0])
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            journal.event("listener-bound", address=["127.0.0.1", port])
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert server.started
                client = cli.HttpClient(host="127.0.0.1", port=port)
                client.login_token = headers["admin"]["Authorization"]
                shell = cli.MultiRAGCLI()
                shell.multirag_client = cli.MultiRAGClient(client, "admin")
                capsys.readouterr()
                # Keep probes deterministic here; the client, authentication, inventory
                # and list/detail routes all run unchanged against this listener.
                with monkeypatch.context() as patch:
                    config = importlib.import_module("config")
                    patch.setattr(
                        config,
                        "read_config",
                        lambda _: {
                            "clickhouse": {"enabled": True, "password": "private-key"},
                            "observability": {"enabled": True},
                            "redis": {"host": "localhost:6379", "db": 3, "password": "private-redis-pass"},
                            "nats": {"host": "localhost", "port": 4223},
                        },
                    )
                    patch.setattr(config.SERVICE_CONFIGS, "configs", config.load_configurations("service_conf.yaml"))
                    patch.setattr(health_utils, "check_olap_alive", lambda _: {"status": "alive", "server_version": "26.5.5.8"})
                    patch.setattr(health_utils, "check_tracing_alive", lambda *_: {"status": "timeout"})
                    patch.setattr(health_utils, "get_redis_info", lambda: {"status": "alive"})
                    patch.setattr(health_utils, "get_nats_info", lambda *_: {"status": "timeout"})
                    for path in (
                        "services",
                        "configs",
                        "services/clickhouse",
                        "services/jaeger",
                        "services/redis",
                        "services/nats",
                        "service_types/olap",
                        "service_types/tracing",
                        "service_types/cache",
                        "service_types/message_queue",
                    ):
                        for denied in ({}, headers["user"]):
                            assert http.get("/api/v1/admin/" + path, headers=denied).status_code in (401, 403)
                        response = client.request("GET", "admin/" + path, use_api_base=True, auth_kind="admin")
                        assert response.status_code == 200 and response.json()["code"] == 0, response.text
                        assert all(secret not in response.text for secret in ("private-key", "connection", "private-redis-pass", "password"))
                        assert response.headers["cache-control"] == "no-store"
                    shell.execute_command(shell.parse_command("LIST CONFIGS;"))
                    safe = capsys.readouterr().out
                    assert "redis" in safe and "private-redis-pass" not in safe and "private-key" not in safe
                    capsys.readouterr()
                    shell.execute_command(shell.parse_command("LIST SERVICES;"))
                    listing = capsys.readouterr().out
                    assert all(word in listing for word in ("clickhouse", "olap", "jaeger", "tracing", "alive", "timeout", "redis", "cache", "nats", "message_queue"))
                    for name, status in (("clickhouse", "alive"), ("jaeger", "timeout"), ("redis", "alive"), ("nats", "timeout")):
                        shell.execute_command(shell.parse_command(f"SHOW SERVICE '{name}';"))
                        assert f"Service {name} is {status}" in capsys.readouterr().out
                    for op in ("SHOW", "SHUTDOWN", "RESTART", "START"):
                        assert shell.parse_command(f"{op} SERVICE 0;")["type"] == "error"
                    for op in ("SHUTDOWN", "RESTART"):
                        with pytest.raises(RuntimeError, match="HTTP 501"):
                            shell.execute_command(shell.parse_command(f"{op} SERVICE 'nats';"))
                    with pytest.raises(RuntimeError, match="not supported"):
                        shell.execute_command(shell.parse_command("START SERVICE 'nats';"))
                for target in ("STORE", "CACHE", "ENGINE", "MQ"):
                    shell.execute_command(shell.parse_command(f"ping {target};"))
                    assert capsys.readouterr().out.strip() == "SUCCESS"
                shell.execute_command(shell.parse_command("LIST BUCKET 'first' OBJECTS;"))
                assert capsys.readouterr().out.strip() == '["dir/first"]'
                shell.execute_command(shell.parse_command("LIST USERS;"))
                listing = capsys.readouterr().out
                assert "admin@sandbox.invalid" in listing and "user@sandbox.invalid" in listing
                assert "access_token" not in listing and "password" not in listing
                for unsupported in ("LIST USERS QUOTA 0;", "LIST USERS STORAGE TOP 3;"):
                    assert shell.parse_command(unsupported)["type"] == "error"
                for command in ("SHOW USERS PLAN SUMMARY;", "SHOW USERS PLAN QUOTA 0;", "SHOW USERS PLAN QUOTA 100;"):
                    with pytest.raises(RuntimeError, match="not supported"):
                        shell.execute_command(shell.parse_command(command))
                params = {"host": "127.0.0.1", "port": port, "type": "admin"}
                shell.run_single_command({**params, "command": "LIVE;"})
                assert capsys.readouterr().out.strip() == "Server is alive"
                assert shell.multirag_client.http_client.login_token is None
                shell.run_single_command({**params, "command": "HEALTH;"})
                assert json.loads(capsys.readouterr().out) == dict.fromkeys(("db", "redis", "message_queue", "doc_engine", "storage", "status"), "ok")
                assert client.request("GET", "/", use_api_base=None, auth_kind=None).json()["code"] == 0
                assert client.request("GET", "admin/users/plan?quota=101", use_api_base=True, auth_kind="admin").json()["code"] == 400
                shell.multirag_client = cli.MultiRAGClient(client, "admin")
                with monkeypatch.context() as patch:
                    patch.setattr(health_utils.REDIS_CONN.REDIS, "xlen", Mock(side_effect=RuntimeError("private-queue")))
                    response = client.request("GET", "healthz", use_api_base=None, auth_kind=None)
                    data = response.json()["data"]
                    assert response.status_code == response.json()["code"] == 500
                    assert data["redis"] == "ok" and data["message_queue"] == data["status"] == "nok"
                    assert "private-queue" not in response.text and "_meta" not in response.text
                with monkeypatch.context() as patch:
                    patch.setattr(health_utils.settings.docStoreConn, "health", lambda: {"status": "red", "error": "private-doc"})
                    response = client.request("GET", "healthz", use_api_base=None, auth_kind=None)
                    assert response.status_code == 500 and response.json()["data"]["doc_engine"] == "nok"
                    assert "private-doc" not in response.text
                    assert client.request("GET", "live", use_api_base=None, auth_kind=None).status_code == 200
                monkeypatch.setattr(store, "health", lambda: False)
                with pytest.raises(RuntimeError, match="unavailable"):
                    shell.execute_command(shell.parse_command("HEALTH;"))
                failed = json.loads(capsys.readouterr().out)
                assert failed["storage"] == failed["status"] == "nok" and "_meta" not in failed
                with pytest.raises(RuntimeError, match="unavailable"):
                    shell.execute_command(shell.parse_command("PING STORE;"))
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                assert not thread.is_alive()
        with socket.socket() as check:
            assert check.connect_ex(("127.0.0.1", port)) != 0
            journal.event("listener-cleanup-readback", port=port, absent=True)
    finally:
        for item in store.conn.list_objects(physical, recursive=True):
            store.conn.remove_object(physical, item.object_name)
        store.conn.remove_bucket(physical)
        assert not store.conn.bucket_exists(physical)
        journal.event("bucket-cleanup-readback", bucket=physical, absent=True)


def test_admin_cannot_toggle_own_activation(sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine]) -> None:
    from api.db.db_models import User

    http, headers, sessions, _ = sandbox_admin_runtime
    rows = http.get("/api/v1/admin/users", headers=headers["admin"]).json()["data"]
    assert {row["email"]: row["is_current"] for row in rows} == {"admin@sandbox.invalid": True, "user@sandbox.invalid": False}
    path = "/api/v1/admin/users/admin@sandbox.invalid/activate"
    for denied in ({}, headers["user"]):
        assert http.put(path, headers=denied, json={"activate_status": "off"}).status_code in (401, 403)
    for value in ("on", "off"):
        rejected = http.put(path, headers=headers["admin"], json={"activate_status": value})
        assert rejected.json()["code"] == 409
    with sessions() as reader:
        assert reader.get(User, "owned-sandbox-admin").is_active is True
    other = http.put("/api/v1/admin/users/user@sandbox.invalid/activate", headers=headers["admin"], json={"activate_status": "off"})
    assert other.json()["code"] == 0
    with sessions() as reader:
        assert reader.get(User, "owned-sandbox-user").is_active is False


def test_admin_password_reset_respects_account_kind(sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine]) -> None:
    from api.db import UserAccountKind
    from api.db.db_models import User
    from api.db.services.user_service import UserService

    http, headers, sessions, _ = sandbox_admin_runtime
    with sessions() as writer:
        for kind in UserAccountKind:
            writer.add(User(id=kind.value, email=f"{kind.value}@example.invalid", nickname=kind.value, account_kind=kind.value, password=None, access_token="unchanged", status="1"))
        writer.commit()

    def stored(kind: str) -> tuple[str | None, str | None, str]:
        with sessions() as reader:
            row = reader.get(User, kind)
            return row.password, row.access_token, row.account_kind

    for kind in ("local", "hybrid", "external"):
        path = f"/api/v1/admin/users/{kind}@example.invalid/password"
        payload = {"new_password": uuid4().hex}
        original = stored(kind)
        for denied in ({}, headers["user"]):
            assert http.put(path, headers=denied, json=payload).status_code in (401, 403)
        assert stored(kind) == original
        response = http.put(path, headers=headers["admin"], json=payload)
        assert payload["new_password"] not in response.text
        if kind == "external":
            assert response.json()["code"] == 409
            assert stored(kind) == original
            continue
        assert response.json()["code"] == 0
        saved = stored(kind)
        assert UserService.verify_password(payload["new_password"], saved[0])
        assert saved[1] is not None and saved[1].startswith("INVALID_") and saved[2] == kind
        repeat = http.put(path, headers=headers["admin"], json=payload)
        assert repeat.json()["code"] == 0 and "Same password" in repeat.json()["message"]
        assert stored(kind) == saved


def test_admin_enterprise_routes_require_admin_without_echoing_input(sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine]) -> None:
    http, headers, _, _ = sandbox_admin_runtime
    for method, target in (
        ("GET", "users/plan?quota=50"),
        ("GET", "roles/permission"),
        ("GET", "sensitive-words"),
        ("POST", "sensitive-words"),
        ("GET", "email/verification"),
        ("POST", "email/verification"),
        ("GET", "white-list"),
        ("POST", "white-list"),
        ("POST", "white-list/batch"),
        ("DELETE", "white-list/batch"),
        ("PUT", "white-list/7"),
        ("DELETE", "white-list/7"),
    ):
        path = "/api/v1/admin/" + target
        for denied in ({}, headers["user"]):
            assert http.request(method, path, headers=denied).status_code in (401, 403)
        reply = http.request(method, path, headers=headers["admin"], json={"password": "private-marker"})
        assert reply.status_code == reply.json()["code"] == 501 and not reply.json().get("data")
        assert "private-marker" not in reply.text


def test_admin_user_list_and_version(sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine]) -> None:
    from api.db.db_models import User
    from common.versions import get_multirag_version

    http, headers, sessions, _ = sandbox_admin_runtime
    path = "/api/v1/admin/users"
    for endpoint in (path, "/api/v1/admin/version"):
        for denied in ({}, headers["user"]):
            assert http.get(endpoint, headers=denied).status_code in (401, 403)
    auth = headers["admin"]
    assert http.get("/api/v1/admin/version", headers=auth).json()["data"] == {"version": get_multirag_version(), "version_type": "open source"}
    with sessions() as db:
        member = db.get(User, "owned-sandbox-user")
        member.is_active = False
        member.nickname = "SECOND_%!"
        for n in range(10):
            db.add(User(id=f"test-order-{n}", email=f"z{n}@example.invalid", nickname="same", is_active=True))
        db.commit()
    assert len(http.get(path, headers=auth).json()["data"]) == 12
    assert len(http.get(path + "?page=0", headers=auth).json()["data"]) == 10
    for query, want in [
        ("page=1&page_size=1", "user@sandbox.invalid"),
        ("keyword=SECOND", "user@sandbox.invalid"),
        ("keyword=_", "user@sandbox.invalid"),
        ("keyword=%25%21", "user@sandbox.invalid"),
        ("keyword=ADMIN%40SANDBOX&status=active", "admin@sandbox.invalid"),
        ("status=inactive", "user@sandbox.invalid"),
        ("sort=descending&order=email&page_size=1", "z9@example.invalid"),
        ("sort=asc&order=nickname&page=1&page_size=1&keyword=same", "z1@example.invalid"),
        ("status=active&keyword=SECOND", ""),
    ]:
        result = http.get(path + "?" + query, headers=auth)
        assert result.status_code == 200 and result.json()["code"] == 0
        rows = result.json()["data"]
        assert [row["email"] for row in rows] == ([want] if want else [])
        for row in rows:
            assert row["is_current"] == (want == "admin@sandbox.invalid")
            assert "password" not in row and "access_token" not in row
    for code, queries in [
        (
            400,
            [
                "page=-1",
                "page_size=0",
                "page=1&page=1",
                "page=9223372036854775807&page_size=10",
                "quota=101",
                "quota=-1",
                "quota=",
                "quota=0&quota=0",
                "days=bad",
                "top=",
                "order=email%20desc",
                "sort=unknown",
                "status=other",
            ],
        ),
        (501, ["role=staff", "plan=pro", "top=10", "quota=0", "quota=100", "days=1", "order=documents"]),
    ]:
        for query in queries:
            response = http.get(path + "?" + query, headers=auth)
            assert response.status_code == code and response.json()["code"] == code and response.json()["data"] is None
    assert http.request("GET", path, json={"enterprise": True}, headers=auth).status_code == 400
    with sessions() as reader:
        assert reader.get(User, "owned-sandbox-user").is_active is False
