"""Read committed provider settings from an owned scratch PostgreSQL DB."""

import base64
import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import sessionmaker

from agent.sandbox import client
from api.db.db_models import SystemSettings
from tests.support.sandbox_admin import sandbox_admin_runtime as sandbox_admin_runtime
from tests.support.web_consumer import tsx_runner


def _variable_path(name: str) -> str:
    return "/api/v1/admin/variables/" + quote(base64.b64encode(name.encode()).decode(), safe="")


@pytest.fixture
def settings_seed_engine(bootstrapped_engine: Engine) -> Iterator[Engine]:
    """Keep this test's complete seed out of other tests' session-scoped tables."""
    from uuid import uuid4

    from sqlalchemy.schema import CreateSchema, DropSchema

    schema = f"sandbox_seed_{uuid4().hex}"
    isolated = bootstrapped_engine.execution_options(schema_translate_map={"usr_ai": schema})
    with isolated.begin() as conn:
        conn.execute(CreateSchema(schema))
        SystemSettings.__table__.create(conn)
    try:
        yield isolated
    finally:
        with isolated.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True))


def test_self_managed_seed_and_runtime_endpoint(settings_seed_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from agent.sandbox.providers.self_managed import SelfManagedProvider
    from api.db.init_data import init_table

    sessions = sessionmaker(settings_seed_engine, expire_on_commit=False)
    for name in ("SANDBOX_PROVIDER_TYPE", "SANDBOX_HOST", "SANDBOX_EXECUTOR_MANAGER_PORT", "SANDBOX_EXECUTOR_MANAGER_POOL_SIZE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(client, "SessionLocal", sessions)
    monkeypatch.setattr(client, "_provider_manager", None)
    monkeypatch.setattr(client, "_provider_signature", None)
    checks = Mock(return_value=Mock(status_code=200))
    monkeypatch.setattr("agent.sandbox.providers.self_managed.requests.get", checks)
    query = select(SystemSettings).where(SystemSettings.name == "sandbox.self_managed")
    with sessions.begin() as db:
        init_table(db)
    default = "http://sandbox-executor-manager:9385"
    with sessions() as reader:
        assert json.loads(reader.scalars(query).one().value)["endpoint"] == default
    assert SelfManagedProvider.get_config_schema()["endpoint"]["default"] == default
    provider = client.get_provider_manager().get_provider()
    assert isinstance(provider, SelfManagedProvider) and provider.endpoint == default
    checks.assert_called_once_with(default + "/healthz", timeout=5)
    custom = {"endpoint": "http://owned-manager:9321", "timeout": 9}
    with sessions.begin() as db:
        db.scalars(query).one().value = json.dumps(custom)
    with sessions.begin() as db:
        init_table(db)
    with sessions() as reader:
        assert json.loads(reader.scalars(query).one().value) == custom
    provider = client.get_provider_manager().get_provider()
    assert isinstance(provider, SelfManagedProvider) and provider.endpoint == custom["endpoint"] and provider.timeout == 9
    checks.assert_called_with("http://owned-manager:9321/healthz", timeout=5)
    monkeypatch.setenv("SANDBOX_HOST", "requested-manager")
    monkeypatch.setenv("SANDBOX_EXECUTOR_MANAGER_PORT", "9527")
    provider = client.get_provider_manager().get_provider()
    assert isinstance(provider, SelfManagedProvider) and provider.endpoint == "http://requested-manager:9527"
    checks.assert_called_with("http://requested-manager:9527/healthz", timeout=5)
    assert checks.call_count == 3
    with sessions() as reader:
        assert json.loads(reader.scalars(query).one().value) == custom


def test_local_provider_uses_committed_settings_with_environment_override(bootstrapped_engine: Engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sessions = sessionmaker(bootstrapped_engine, expire_on_commit=False)
    saved = {"python_bin": sys.executable, "work_dir": str(tmp_path / "runs"), "timeout": 9, "max_artifacts": 2}
    with sessions() as db:
        db.add_all(
            [
                SystemSettings(name="sandbox.provider_type", source="config", data_type="string", value="local"),
                SystemSettings(name="sandbox.local", source="config", data_type="json", value=json.dumps(saved)),
            ]
        )
        db.commit()
    for name in list(os.environ):
        if name.startswith("SANDBOX_LOCAL_"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(client, "SessionLocal", sessions)
    monkeypatch.setattr(client, "_provider_manager", None)
    monkeypatch.delenv("SANDBOX_PROVIDER_TYPE", raising=False)
    monkeypatch.setenv("SANDBOX_LOCAL_ENABLED", "true")
    monkeypatch.setenv("SANDBOX_LOCAL_TIMEOUT", "3")
    try:
        manager = client.get_provider_manager()
        assert manager.get_provider_name() == "local"
        provider = manager.get_provider()
        assert provider is not None
        assert provider.timeout == 3
        assert provider.max_artifacts == 2
        result = client.execute_code('def main(value): return {"value": value}', arguments={"value": False})
        assert result.exit_code == 0, result.stderr
        assert result.metadata["result_value"] == {"value": False}
        assert list((tmp_path / "runs").iterdir()) == []
        # Independent session: selection and overrides did not mutate saved config.
        with sessions() as db:
            readback = db.scalars(select(SystemSettings).where(SystemSettings.name == "sandbox.local")).one()
            assert json.loads(readback.value) == saved
    finally:
        client.reload_provider()
        with sessions() as db:
            for setting in db.scalars(select(SystemSettings).where(SystemSettings.name.in_(("sandbox.provider_type", "sandbox.local")))):
                db.delete(setting)
            db.commit()


def test_admin_variables_cli_routes_and_committed_sql(bootstrapped_engine: Engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run both CLI source and registered admin routes against the scratch DB."""
    import importlib
    import socket
    import subprocess
    import threading
    import time
    import uuid

    import httpx
    import uvicorn
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from api.db.db_models import User, get_db
    from api.db.services.user_service import UserService
    from common import settings

    repo = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(repo / "admin/server"))
    monkeypatch.setattr(settings, "SECRET_KEY", "owned-admin-vars-secret")
    auth = importlib.import_module("auth")
    routes = importlib.import_module("routes")
    sessions = sessionmaker(bootstrapped_engine, expire_on_commit=False)
    monkeypatch.setattr(auth, "SessionLocal", sessions)
    admin_id, user_id = uuid.uuid4().hex, uuid.uuid4().hex
    email = f"{admin_id}@example.invalid"
    password = "scratch-variable-password"
    prefix = "batch18."
    with sessions() as db:
        UserService.save(db, id=admin_id, email=email, nickname="variable-admin", password=password, is_superuser=True, is_active=True, access_token="active", status="1")
        db.add(User(id=user_id, email=f"{user_id}@example.invalid", nickname="normal", is_superuser=False, is_active=True, access_token="active", status="1"))
        db.add_all(
            [
                SystemSettings(name=prefix + name, source="admin", data_type=kind, value=value)
                for name, kind, value in [
                    ("mail.port", "integer", "15"),
                    ("mail.server", "string", "before"),
                    ("mail.use_tls", "boolean", "true"),
                    ("json", "json", "{}"),
                    ("unsupported", "float", "1.5"),
                    ("literal_%a", "string", "literal"),
                    ("literalXXa", "string", "wildcard"),
                ]
            ]
        )
        db.commit()

    def get_scratch_db() -> Iterator[Session]:
        with sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(routes.admin_router, prefix="/api/v1/admin")
    app.dependency_overrides[get_db] = get_scratch_db
    token = auth.admin_manager.create_access_token(data={"sub": admin_id})
    headers = {"Authorization": f"Bearer {token}"}

    def snapshot() -> str:
        with bootstrapped_engine.connect() as reader:
            return reader.execute(text("SELECT jsonb_agg(to_jsonb(s) ORDER BY name)::text FROM usr_ai.t_ai_system_settings s WHERE name LIKE 'batch18.%' OR name LIKE 'sandbox.batch18%'")).scalar_one()

    with TestClient(app) as client:
        # Names follow the database collation, which can differ from Python's
        # Unicode ordering (for example literal_%a versus literalXXa in en_US).
        with bootstrapped_engine.connect() as reader:
            ordered_names = list(reader.scalars(text("SELECT name FROM usr_ai.t_ai_system_settings ORDER BY name ASC")))
        response = client.get("/api/v1/admin/variables", headers=headers)
        assert response.status_code == 200 and response.json()["code"] == 0
        assert client.get("/api/v1/admin/variables?var_name=mail", headers=headers).status_code == 400
        assert client.get("/api/v1/admin/variables/!!!", headers=headers).json()["code"] != 0
        rows = response.json()["data"]
        assert [row["name"] for row in rows] == ordered_names
        assert all(row["setting_type"] == "config" and "source" not in row for row in rows)
        response = client.get(_variable_path(prefix + "mail."), headers=headers).json()
        assert response["code"] == 0 and len(response["data"]) == 3
        assert [row["name"] for row in response["data"]] == [name for name in ordered_names if name.startswith(prefix + "mail.")]
        response = client.get(_variable_path(prefix + "literal"), headers=headers).json()
        assert response["code"] == 0 and [row["name"] for row in response["data"]] == [name for name in ordered_names if name.startswith(prefix + "literal")]
        response = client.get(_variable_path(prefix + "literal_%"), headers=headers).json()
        assert [row["name"] for row in response["data"]] == [prefix + "literal_%a"]
        for name, value in [
            (prefix + "mail.port", "0"),
            (prefix + "mail.use_tls", "false"),
            (prefix + "mail.server", ""),
            (prefix + "mail", "exact"),
            ("sandbox.batch18", '{"enabled":false}'),
            (prefix + "feature.enabled", "false"),
        ]:
            assert client.put("/api/v1/admin/variables", json={"var_name": name, "var_value": value}, headers=headers).json()["code"] == 0
            with sessions() as reader:
                assert reader.get(SystemSettings, name).value == value
        exact = client.get(_variable_path(prefix + "mail"), headers=headers).json()["data"]
        assert [row["name"] for row in exact] == [prefix + "mail"]
        before = snapshot()
        bad = [
            None,
            {},
            {"var_name": prefix + "mail.port"},
            {"var_name": "", "var_value": "x"},
            {"var_name": prefix + "mail.port", "var_value": "1.5"},
            {"var_name": prefix + "mail.use_tls", "var_value": "0"},
            {"var_name": prefix + "json", "var_value": "NaN"},
            {"var_name": prefix + "unsupported", "var_value": "1.0"},
            {"var_name": "sandbox.batch18_new", "var_value": "{"},
            {"var_name": prefix + "new.enabled", "var_value": "yes"},
            {"var_name": prefix + "mail.port", "var_value": 0},
            {"var_name": prefix + "mail.use_tls", "var_value": False},
            {"var_name": prefix + "mail.server", "var_value": None},
        ]
        for payload in bad:
            response = client.put("/api/v1/admin/variables", json=payload, headers=headers)
            assert response.status_code == 422 or response.json()["code"] != 0
            assert snapshot() == before
        normal = auth.admin_manager.create_access_token(data={"sub": user_id})
        for denied in ({}, {"Authorization": "Bearer invalid"}, {"Authorization": f"Bearer {normal}"}):
            response = client.put("/api/v1/admin/variables", json={"var_name": prefix + "mail.port", "var_value": "42"}, headers=denied)
            assert response.status_code in {401, 403}
            assert snapshot() == before

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        for command, success in [
            ("SET VAR batch18.mail.port 0;", True),
            ("SET VAR batch18.mail.use_tls false;", True),
            ("SET VAR batch18.mail.server '';", True),
            ("SET VAR sandbox.batch18 '{\"enabled\":false}';", True),
            ("SHOW VAR batch18.mail.;", True),
            ("LIST VARS;", True),
            ("LIST USER 'member+stats@example.invalid' LOGS;", False),
            ("LIST USER 'member+stats@example.invalid' LOGS 30;", False),
            ("STATS USER 'member+stats@example.invalid' DAY;", False),
            ("STATS USERS TOP 7;", False),
            ("STATS SUMMARY;", False),
            ("SET VAR batch18.mail.port invalid;", False),
            ("SHOW VAR missing_batch18;", False),
            ("SET VAR batch18.mail.port;", False),
        ]:
            before = snapshot()
            result = subprocess.run(
                [sys.executable, str(repo / "admin/client/multirag_cli.py"), "-h", "127.0.0.1", "-p", str(port), "-u", email, "-w", password, command],
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert (result.returncode == 0) == success, (command, result.returncode, result.stdout, result.stderr)
            if command.startswith(("STATS ", "LIST USER ")):
                assert "not supported" in result.stderr and "member+stats" not in result.stderr
            if command == "LIST VARS;":
                with bootstrapped_engine.connect() as reader:
                    ordered_names = list(reader.scalars(text("SELECT name FROM usr_ai.t_ai_system_settings ORDER BY name ASC")))
                table = [[cell.strip() for cell in line.split("|")[1:-1]] for line in result.stdout.splitlines() if line.startswith("|")]
                name_column = table[0].index("name")
                assert [row[name_column] for row in table[1:]] == ordered_names
            if not success:
                assert snapshot() == before
        # Every CLI login rotates the marker. Reject the stale token and
        # sign in again through the actual password-encryption path.
        monkeypatch.syspath_prepend(str(repo / "admin/client"))
        encrypt_password = importlib.import_module("user").encrypt_password
        with httpx.Client(base_url=f"http://127.0.0.1:{port}") as client:
            path = _variable_path(prefix + "mail.server")
            assert client.get(path, headers=headers).status_code in (401, 403)
            login = client.post("/api/v1/admin/login", json={"email": email, "password": encrypt_password(password)})
            assert login.json()["code"] == 0
            rows = client.get(path, headers={"Authorization": login.headers["Authorization"]}).json()["data"]
            assert rows[0]["value"] == ""
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()
        assert not thread.is_alive()
        with sessions() as db:
            db.execute(text("DELETE FROM usr_ai.t_ai_system_settings WHERE name LIKE 'batch18.%' OR name LIKE 'sandbox.batch18%'"))
            for user in db.scalars(select(User).where(User.id.in_((admin_id, user_id)))):
                db.delete(user)
            db.commit()


def test_admin_operation_logs_require_admin_and_validate_parameters(sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine]) -> None:
    http, headers, _, _ = sandbox_admin_runtime
    path = "/api/v1/admin/logs"
    for query in ("?user_name=private%2Bname%40example.invalid", "?user_name=private&days=30"):
        for denied in ({}, headers["user"]):
            assert http.get(path + query, headers=denied).status_code in {401, 403}
        reply = http.get(path + query, headers=headers["admin"])
        assert reply.status_code == 501 and reply.json()["code"] == 501 and not reply.json().get("data")
        assert "not supported" in reply.json()["message"] and "private" not in reply.text
    for query in (
        "",
        "days=7",
        "user_name=+",
        "user_name=a&user_name=b",
        "user_name=a&days=",
        "user_name=a&days=-1",
        "user_name=a&days=0",
        "user_name=a&days=1.5",
        "user_name=a&days=%2B1",
        "user_name=a&days=1&days=2",
        "user_name=a&days=9223372036854775808",
        "user_name=a&scope=all",
    ):
        reply = http.get(path + "?" + query, headers=headers["admin"])
        assert reply.status_code == 400 and reply.json()["code"] == 400 and not reply.json().get("data")


def test_admin_token_stats_require_admin_and_validate_parameters(sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine]) -> None:
    http, headers, _, _ = sandbox_admin_runtime
    path = "/api/v1/admin/stats/token"
    for suffix in (
        "?user_name=private%2Bname%40example.invalid",
        "?user_name=private&granularity=MoNtH&from=2024-02-29&to=2024-02-29",
        "/users?top=10",
        "/summary",
        "/summary?from=2024-02-29+01%3A02%3A03&to=2024-02-29",
    ):
        for denied in ({}, headers["user"]):
            assert http.get(path + suffix, headers=denied).status_code in {401, 403}
        reply = http.get(path + suffix, headers=headers["admin"])
        assert reply.status_code == 501 and reply.json()["code"] == 501 and not reply.json().get("data")
        assert "not supported" in reply.json()["message"] and "private" not in reply.text
    for invalid in (
        "",
        "?user_name=+",
        "?user_name=a&user_name=b",
        "?user_name=a&granularity=minute",
        "?user_name=a&granularity=day&granularity=hour",
        "/users",
        "/users?top=-1",
        "/users?top=0",
        "/users?top=1.5",
        "/users?top=2&top=3",
        "/users?top=99999999999999999999",
        "/summary?user_name=x",
        "/summary?to=",
        "/summary?from=2025-02-29",
        "/summary?from=2024-03-01&to=2024-02-01",
        "/summary?from=2024-01-01&from=2024-01-01",
    ):
        reply = http.get(path + invalid, headers=headers["admin"])
        assert reply.status_code == 400 and reply.json()["code"] == 400 and not reply.json().get("data")


def test_admin_plan_summary_requires_admin_and_reports_unsupported(sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine]) -> None:
    http, headers, _, _ = sandbox_admin_runtime
    path = "/api/v1/admin/users/plan/summary"
    for denied in ({}, headers["user"]):
        assert http.get(path, headers=denied).status_code in {401, 403}
    reply = http.get(path, headers=headers["admin"])
    assert reply.status_code == 501 and reply.json()["code"] == 501 and not reply.json().get("data")
    assert reply.json()["message"] == "User plan summary is not supported"


def test_admin_sandbox_identity_strict_types_defaults_and_no_denied_effects(
    sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    http, headers, sessions, _engine = sandbox_admin_runtime

    def snapshot() -> list[tuple[str, str]]:
        with sessions() as reader:
            return list(reader.execute(select(SystemSettings.name, SystemSettings.value).order_by(SystemSettings.name)))

    base = "/api/v1/admin/sandbox"
    before = snapshot()
    for denied in ({}, headers["user"], {"Authorization": "Bearer ordinary-user-access-token"}):
        for method, path, body in [
            ("GET", "/providers", None),
            ("GET", "/providers/ssh/schema", None),
            ("GET", "/config", None),
            ("POST", "/config", {"provider_type": "local", "config": {}, "set_active": True}),
            ("POST", "/test", {"provider_type": "local", "config": {"work_dir": str(tmp_path / "forbidden")}}),
        ]:
            response = http.request(method, base + path, headers=denied, **({"json": body} if body is not None else {}))
            assert response.status_code in {401, 403}
            assert snapshot() == before
            assert not (tmp_path / "forbidden").exists()
    providers = http.get(base + "/providers", headers=headers["admin"]).json()["data"]
    assert {item["id"] for item in providers} == {"local", "ssh", "self_managed", "aliyun_codeinterpreter", "e2b", "tenki"}
    assert next(item for item in providers if item["id"] == "local")["available"] is False
    defaults = http.get(base + "/config", headers=headers["admin"]).json()["data"]
    assert defaults["config"]["endpoint"] == "http://sandbox-executor-manager:9385"
    assert "enable_seccomp" not in defaults["config"]
    schema = http.get(base + "/providers/self_managed/schema", headers=headers["admin"]).json()["data"]
    assert schema["enable_seccomp"]["type"] == "boolean" and schema["enable_seccomp"]["readonly"]
    disabled = http.post(base + "/config", headers=headers["admin"], json={"provider_type": "local", "config": {}})
    assert disabled.json()["code"] != 0 and snapshot() == before
    monkeypatch.setenv("SANDBOX_LOCAL_ENABLED", "true")
    for payload in [
        {"provider_type": "local", "config": {"timeout": True}},
        {"provider_type": "local", "config": {"timeout": 1.5}},
        {"provider_type": "local", "config": {"max_artifacts": -1}},
        {"provider_type": "local", "config": {"local_enabled": True}},
        {"provider_type": "local", "config": {"unknown": 1}},
        {"provider_type": "self_managed", "config": {"enable_seccomp": True}},
        {"provider_type": "local", "config": {}, "set_active": "false"},
        {"provider_type": "local", "config": []},
    ]:
        response = http.post(base + "/config", headers=headers["admin"], json=payload)
        assert response.status_code == 422 or response.json()["code"] != 0
        assert snapshot() == before
    local = {"python_bin": sys.executable, "work_dir": str(tmp_path / "runs"), "max_artifacts": 0, "timeout": 5}
    response = http.post(base + "/config", headers=headers["admin"], json={"provider_type": "local", "config": local})
    assert response.json()["code"] == 0, response.text
    with sessions() as reader:
        assert reader.get(SystemSettings, "sandbox.provider_type").value == "local"
        assert json.loads(reader.get(SystemSettings, "sandbox.local").value)["max_artifacts"] == 0
    before_test = snapshot()
    result = http.post(base + "/test", headers=headers["admin"], json={"provider_type": "local", "config": local})
    assert result.json()["code"] == 0 and result.json()["data"]["success"] is True, result.text
    details = result.json()["data"]["details"]
    assert details["exit_code"] == 0
    assert "2 + 2 = 4" in details["stdout"]
    assert 'JSON dump: {"test": "data", "value": 123}' in details["stdout"]
    assert "Math.sqrt(16) = 4.0" in details["stdout"]
    assert "TEST_PASSED" in details["stdout"]
    assert snapshot() == before_test
    assert list((tmp_path / "runs").iterdir()) == []
    assert client.execute_code("def main(): return False").metadata["result_value"] is False
    cached = client.get_provider_manager()
    # Simulates another process committing configuration without touching this cache.
    with sessions() as writer:
        row = writer.get(SystemSettings, "sandbox.local")
        value = json.loads(row.value)
        value["timeout"] = 7
        row.value = json.dumps(value)
        writer.commit()
    fresh = client.get_provider_manager()
    assert fresh is not cached and fresh.get_provider().timeout == 7
    before = snapshot()
    monkeypatch.setenv("SANDBOX_LOCAL_TIMEOUT", "2")
    effective = http.get(base + "/config", headers=headers["admin"]).json()["data"]
    assert effective["config"]["timeout"] == 7 and "timeout" in effective["environment_overrides"]
    assert client.get_provider_manager().get_provider().timeout == 2
    assert snapshot() == before


def test_admin_sandbox_secret_redaction_inactive_save_and_atomic_rollback(sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine], monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    http, headers, sessions, _engine = sandbox_admin_runtime
    base = "/api/v1/admin/sandbox"
    payload = {"provider_type": "ssh", "set_active": False, "config": {"host": "owned.invalid", "username": "runner", "password": "owned-only-secret", "max_artifacts": 0}}
    response = http.post(base + "/config", headers=headers["admin"], json=payload)
    assert response.json()["code"] == 0, response.text
    assert "owned-only-secret" not in response.text
    assert response.json()["data"]["active_provider_type"] == "self_managed"
    for path in (base + "/config?provider_type=ssh", _variable_path("sandbox.ssh")):
        response = http.get(path, headers=headers["admin"])
        assert "owned-only-secret" not in response.text
    for missing_secret in (True, False):
        config = {"host": "owned.invalid", "username": "runner", "private_key": "owned-new-key"} if not missing_secret else {"host": "owned.invalid", "username": "runner"}
        if not missing_secret:
            config["password"] = ""
        response = http.post(base + "/config", headers=headers["admin"], json={"provider_type": "ssh", "config": config, "set_active": False})
        assert response.json()["code"] == 0, response.text
        with sessions() as reader:
            saved = json.loads(reader.get(SystemSettings, "sandbox.ssh").value)
            assert saved["password"] == ("owned-only-secret" if missing_secret else "")
            if not missing_secret:
                assert saved["private_key"] == "owned-new-key"
            assert reader.get(SystemSettings, "sandbox.provider_type") is None
    monkeypatch.setenv("SANDBOX_LOCAL_ENABLED", "true")

    def fail_selector(session: Session, *_args: Any) -> None:
        if any(isinstance(row, SystemSettings) and row.name == "sandbox.provider_type" for row in session.new):
            raise RuntimeError("Owned failure before selector commit")

    event.listen(Session, "before_flush", fail_selector)
    try:
        response = http.post(base + "/config", headers=headers["admin"], json={"provider_type": "local", "config": {}})
        assert response.json()["code"] != 0
    finally:
        event.remove(Session, "before_flush", fail_selector)
    with sessions() as reader:
        assert reader.get(SystemSettings, "sandbox.local") is None
        assert reader.get(SystemSettings, "sandbox.provider_type") is None


def test_admin_sandbox_test_failure_always_destroys_and_does_not_write(sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine], monkeypatch: pytest.MonkeyPatch) -> None:
    import sandbox_service

    http, headers, sessions, _engine = sandbox_admin_runtime
    destroyed: list[str] = []
    executed: list[bool] = []

    class Provider:
        def initialize(self, config: dict[str, Any]) -> bool:
            return True

        def create_instance(self, template: str) -> Any:
            from agent.sandbox.providers.base import SandboxInstance

            return SandboxInstance("owned-instance", "e2b", "running", {})

        def execute_code(self, *_args: Any, **_kwargs: Any) -> Any:
            executed.append(True)
            raise TimeoutError("Owned test timeout")

        def destroy_instance(self, instance_id: str) -> bool:
            destroyed.append(instance_id)
            return True

        @staticmethod
        def get_config_schema() -> dict[str, Any]:
            return {}

        def validate_config(self, config: dict[str, Any]) -> tuple[bool, str | None]:
            return True, None

    monkeypatch.setitem(sandbox_service.SandboxMgr.PROVIDER_CLASSES, "e2b", Provider)
    response = http.post("/api/v1/admin/sandbox/test", headers=headers["admin"], json={"provider_type": "e2b", "config": {}})
    assert response.json()["code"] != 0
    assert executed == [True] and destroyed == ["owned-instance"]
    with sessions() as reader:
        assert list(reader.scalars(select(SystemSettings))) == []


def test_tenki_admin_real_login_settings_and_probe(sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine], monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from agent.sandbox.providers import tenki
    from agent.sandbox.result_protocol import RESULT_MARKER_PREFIX
    from api.db.db_models import User
    from api.db.services.user_service import UserService

    http, headers, sessions, _ = sandbox_admin_runtime
    base = "/api/v1/admin/sandbox"
    for key in os.environ.copy():
        if key.startswith("TENKI_"):
            monkeypatch.delenv(key)
    password = "owned-" + os.urandom(12).hex()
    with sessions() as writer:
        user = writer.get(User, "owned-sandbox-admin")
        user.password = UserService.hash_password(password)
        email = user.email
        writer.commit()
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "admin/client"))
    login = http.post("/api/v1/admin/login", json={"email": email, "password": importlib.import_module("user").encrypt_password(password)})
    assert login.status_code == 200 and login.json()["code"] == 0
    admin = {"Authorization": login.headers["Authorization"]}

    def snapshot() -> dict[str, str]:
        with sessions() as reader:
            return {row.name: row.value for row in reader.scalars(select(SystemSettings))}

    sdk = MagicMock()
    monkeypatch.setattr(tenki, "_load_sdk", lambda: sdk)
    box = sdk.Client.return_value.create.return_value
    box.fs.list.return_value = []
    key = "tk_" + os.urandom(10).hex()
    marker = base64.b64encode(json.dumps({"present": True, "type": "json", "value": {"ok": True}}).encode()).decode()
    box.exec.return_value = SimpleNamespace(
        stdout_text="TEST_PASSED\n" + RESULT_MARKER_PREFIX + marker + "\n", stderr_text=key, exit_code=0, timed_out=False, stdout_truncated=False, stderr_truncated=False
    )
    payload = {"provider_type": "tenki", "config": {"base_url": "https://testing.invalid", "api_key": key, "allow_outbound": False, "timeout": 8}, "set_active": False}
    before = snapshot()
    for denied in ({}, headers["user"]):
        assert http.get(base + "/providers/tenki/schema", headers=denied).status_code in (401, 403)
        for action in ("test", "config"):
            assert http.post(base + "/" + action, headers=denied, json=payload).status_code in (401, 403)
        assert snapshot() == before
    sdk.Client.assert_not_called()
    schema = http.get(base + "/providers/tenki/schema", headers=admin).json()["data"]
    assert schema["api_key"]["secret"] and schema["allow_outbound"]["default"] is False and "project_id" not in schema
    response = http.post(base + "/test", headers=admin, json={"provider_type": "tenki", "config": payload["config"]})
    assert key not in response.text and response.json()["data"]["success"] is True and snapshot() == before
    assert box.close.call_count == 1 and sdk.Client.call_args.kwargs["base_url"] == "https://testing.invalid"
    save = http.post(base + "/config", headers=admin, json=payload)
    assert key not in save.text and save.json()["code"] == 0
    saved = snapshot()
    assert saved.get("sandbox.provider_type") == before.get("sandbox.provider_type")
    stored = json.loads(saved["sandbox.tenki"])
    assert stored["api_key"] == key and stored["allow_outbound"] is False and stored["timeout"] == 8
    reopened = http.get(base + "/config?provider_type=tenki", headers=admin)
    assert key not in reopened.text and reopened.json()["data"]["configured_secrets"] == ["api_key"]
    for action in ("test", "config"):
        bad = http.post(base + "/" + action, headers=admin, json={"provider_type": "tenki", "config": {"base_url": "https://changed.invalid"}})
        assert bad.json()["code"] != 0 and snapshot() == saved
    assert sdk.Client.call_count == 1
    updated = {"provider_type": "tenki", "config": {"base_url": stored["base_url"], "timeout": 12}}
    box.exec.side_effect = ValueError("untrusted " + key)
    failed = http.post(base + "/test", headers=admin, json=updated)
    assert failed.json()["code"] != 0 and key not in failed.text and snapshot() == saved and box.close.call_count == 2
    box.exec.side_effect = None
    activate = http.post(base + "/config", headers=admin, json=updated)
    assert activate.json()["code"] == 0 and key not in activate.text
    actual = snapshot()
    assert actual["sandbox.provider_type"] == "tenki"
    assert json.loads(actual["sandbox.tenki"])["api_key"] == key
    assert client.execute_code("def main(): return True").metadata["result_value"] == {"ok": True}
    assert box.close.call_count == 3 and sdk.Client.call_args.kwargs["auth_token"] == key
    assert snapshot() == actual


@pytest.mark.external_consumer
def test_actual_web_sandbox_admin_client(sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import socket
    import subprocess
    import threading
    import time

    import uvicorn

    http, headers, sessions, engine = sandbox_admin_runtime
    checkout = Path(os.environ.get("WEB_SANDBOX_CHECKOUT", "/Users/xldu/project/web"))
    runner = tsx_runner(checkout)
    assert runner.is_file(), "The fixed Web consumer and dependencies are required."
    monkeypatch.setenv("SANDBOX_LOCAL_ENABLED", "true")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    evidence = Path(os.environ.get("SANDBOX_VALIDATION_EVIDENCE", str(tmp_path)))
    evidence.mkdir(exist_ok=True, parents=True)
    resource = evidence / "web-consumer-listener.json"
    resource.write_text(json.dumps({"host": "127.0.0.1", "port": port, "pid": os.getpid(), "closed": False}))
    server = uvicorn.Server(uvicorn.Config(http.app, log_level="error", lifespan="off"))
    thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
    thread.start()
    local_root = tmp_path / "web-runs"
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        result = subprocess.run(
            [str(runner), "--tsconfig", str(checkout / "tsconfig.app.json"), str(Path(__file__).resolve().parents[1] / "support/sandbox_admin_web_consumer.mts")],
            cwd=checkout,
            capture_output=True,
            text=True,
            timeout=60,
            env={
                **os.environ,
                "WEB_SANDBOX_CHECKOUT": str(checkout),
                "SANDBOX_ADMIN_BASE": f"http://127.0.0.1:{port}",
                "SANDBOX_ADMIN_TOKEN": headers["admin"]["Authorization"].removeprefix("Bearer "),
                "SANDBOX_NORMAL_TOKEN": headers["user"]["Authorization"].removeprefix("Bearer "),
                "SANDBOX_PYTHON_BIN": sys.executable,
                "SANDBOX_LOCAL_ROOT": str(local_root),
            },
        )
        assert result.returncode == 0, result.stdout + result.stderr
        receipt = json.loads(result.stdout.splitlines()[-1])
        assert receipt["passed"] and receipt["actualLocalProbe"] and receipt["ordinaryUserDenied"]
        with sessions() as reader:
            saved = json.loads(reader.get(SystemSettings, "sandbox.local").value)
            assert saved["timeout"] == 4 and saved["max_artifacts"] == 0
            assert reader.get(SystemSettings, "sandbox.provider_type").value == "local"
        assert list(local_root.iterdir()) == []
        receipt["web_sha"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True).strip()
        (evidence / "web-consumer-receipt.json").write_text(json.dumps(receipt, indent=2))
    finally:
        server.should_exit = True
        thread.join(10)
        listener.close()
        assert not thread.is_alive()
        probe = socket.socket()
        assert probe.connect_ex(("127.0.0.1", port)) != 0
        probe.close()
        resource.write_text(json.dumps({"host": "127.0.0.1", "port": port, "pid": os.getpid(), "closed": True}))


def test_admin_service_list_and_details_share_service_names(sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine], monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    from concurrent.futures import ThreadPoolExecutor

    from api.utils import health_utils

    http, headers, _, _ = sandbox_admin_runtime
    config = sys.modules["config"]
    monkeypatch.setenv("DOC_ENGINE", "milvus")
    monkeypatch.setattr(health_utils, "get_redis_info", lambda: {"status": "alive"})
    with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as pool:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(6)

        def broker() -> None:
            for _ in range(2):
                with listener.accept()[0] as conn:
                    conn.sendall(b'INFO {"server_id":"scratch"}\r\n')

        first = config.RetrievalConfig(id=0, name="es", host="-", port=0, service_type="retrieval", retrieval_type="elasticsearch", detail_func_name="unused")
        monkeypatch.setattr(config, "read_config", lambda _: {"nats": {"host": "127.0.0.1", "port": listener.getsockname()[1]}, "redis": {"host": "localhost:6379", "password": "hidden"}})
        monkeypatch.setattr(config.SERVICE_CONFIGS, "configs", [first, *config.load_configurations("scratch")])
        path = "/api/v1/admin/services"
        for denied in ({}, headers["user"]):
            assert http.get(path, headers=denied).status_code in {401, 403}
        serving = pool.submit(broker)
        response = http.get(path, headers=headers["admin"])
        rows = response.json()["data"]
        assert [(r["type"], r["name"], r["status"]) for r in rows] == [("message_queue", "nats", "alive"), ("cache", "redis", "alive")]
        assert "hidden" not in response.text
        for row in rows:
            detail = http.get(f"{path}/{row['name']}", headers=headers["admin"])
            assert detail.json()["data"]["name"] == row["name"] and "hidden" not in detail.text
        serving.result()
        for bad in ("0", "1", "nats1", "Nats", "nats%2Fextra", "%2500"):
            missing = http.get(f"{path}/{bad}", headers=headers["admin"])
            assert missing.status_code == 404 and "hidden" not in missing.text
        for verb in ("DELETE", "PUT"):
            for denied in ({}, headers["user"]):
                assert http.request(verb, f"{path}/nats", headers=denied).status_code in {401, 403}
            assert http.request(verb, f"{path}/0", headers=headers["admin"]).status_code == 404
            unsupported = http.request(verb, f"{path}/nats", headers=headers["admin"])
            assert unsupported.status_code == unsupported.json()["code"] == 501
        assert http.post(f"{path}/nats", headers=headers["admin"]).status_code == 405


def test_admin_storage_inventory_tracks_active_backend(sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.utils import health_utils

    http, headers, _, _ = sandbox_admin_runtime
    config = sys.modules["config"]
    inventory = {
        "minio": {"host": "minio:9000", "user": "hidden", "password": "hidden"},
        "s3": {"endpoint_url": "https://[::1]:9443", "access_key": "hidden", "bucket": "hidden", "session_token": "hidden"},
        "redis": {"host": "localhost:6379", "password": "hidden"},
    }
    monkeypatch.setattr(config, "read_config", lambda _: inventory)
    monkeypatch.setattr(config.SERVICE_CONFIGS, "configs", config.load_configurations("scratch"))
    calls = []

    def observe(tag: str) -> dict[str, str]:
        calls.append(tag)
        return {"status": "alive"}

    monkeypatch.setattr(health_utils, "check_minio_alive", lambda: observe("minio"))
    monkeypatch.setattr(health_utils, "get_redis_info", lambda: {"status": "alive"})

    def read_only() -> tuple[bool, dict[str, str]]:
        observe("s3")
        return True, {"elapsed": "2.0", "health": "hidden"}

    monkeypatch.setattr(health_utils, "check_storage", read_only)
    root = "/api/v1/admin"
    for denied in ({}, headers["user"]):
        for url in ("services", "service_types/storage_engine", "services/s3"):
            assert http.get(f"{root}/{url}", headers=denied).status_code in {401, 403}
    assert not calls
    for mode, expected in (("AWS_S3", "s3"), ("MINIO", "minio"), ("OSS", None)):
        monkeypatch.setenv("STORAGE_IMPL", mode)
        calls.clear()
        listing = http.get(root + "/services", headers=headers["admin"])
        typed = http.get(root + "/service_types/storage_engine", headers=headers["admin"])
        rows = listing.json()["data"]
        assert "hidden" not in listing.text + typed.text
        assert [(r["type"], r["name"]) for r in rows] == ([("storage_engine", expected), ("cache", "redis")] if expected else [("cache", "redis")])
        assert len(typed.json()["data"]) == int(bool(expected))
        if expected:
            (named,) = typed.json()["data"]
            assert (named["type"], named["name"]) == ("storage_engine", expected)
            detail = http.get(root + f"/services/{expected}", headers=headers["admin"])
            assert "hidden" not in detail.text
            value = detail.json()["data"]
            assert (value["type"], value["name"], value["status"]) == ("storage_engine", expected, "alive")
            assert set(value) == {"name", "type", "host", "port", "elapsed", "status", "message"}
            if expected == "s3":
                assert (value["host"], value["port"]) == ("::1", 9443)
        assert http.get(f"{root}/services/{len(rows)}", headers=headers["admin"]).json()["code"] != 0
        assert calls == ([expected] * 3 if expected else [])
