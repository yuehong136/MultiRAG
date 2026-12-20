"""Authenticated admin HTTP and CLI probes on an isolated bucket and database."""

import importlib
import inspect
import socket
import threading
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import uvicorn
from sqlalchemy import Engine

from common import resources
from core.utils.milvus_conn import MilvusConnection
from core.utils.minio_conn import MultiRAGMinio
from tests.integration.test_sandbox_provider_settings import sandbox_admin_runtime as sandbox_admin_runtime
from tests.support.resource_journal import ResourceJournal


def test_admin_probes_and_scoped_listing(sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    http, headers, _, _ = sandbox_admin_runtime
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
            server = uvicorn.Server(uvicorn.Config(http.app, log_level="error", lifespan="off"))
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
                for target in ("STORE", "CACHE", "ENGINE", "MQ"):
                    shell.execute_command(shell.parse_command(f"ping {target};"))
                    assert capsys.readouterr().out.strip() == "SUCCESS"
                shell.execute_command(shell.parse_command("LIST BUCKET 'first' OBJECTS;"))
                assert capsys.readouterr().out.strip() == '["dir/first"]'
                monkeypatch.setattr(store, "health", lambda: False)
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
