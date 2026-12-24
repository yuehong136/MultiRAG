"""Registered sandbox admin routes over an owned scratch database."""

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import sessionmaker

from agent.sandbox import client


@pytest.fixture
def sandbox_admin_runtime(postgres_service: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[Any, dict[str, dict[str, str]], Any, Engine]]:
    """Registered admin routes and independent SQL readers in a manifested DB."""
    import importlib
    from collections.abc import Iterator

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import Session

    from api.db.db_models import User, get_db
    from common import settings
    from tests.support.database import scratch_database

    repo = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(repo / "admin/server"))
    monkeypatch.setattr(settings, "SECRET_KEY", "owned-sandbox-admin-secret")
    auth = importlib.import_module("auth")
    routes = importlib.import_module("routes")
    evidence = Path(os.environ.get("SANDBOX_VALIDATION_EVIDENCE", str(tmp_path))) / "sql"
    with scratch_database(evidence) as engine:
        sessions = sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(auth, "SessionLocal", sessions)
        monkeypatch.setattr(client, "SessionLocal", sessions)
        for name in list(os.environ):
            if name.startswith("SANDBOX_LOCAL_") or name == "SANDBOX_PROVIDER_TYPE":
                monkeypatch.delenv(name)
        with sessions() as db:
            for role in ("admin", "user"):
                db.add(User(id=f"owned-sandbox-{role}", email=f"{role}@sandbox.invalid", nickname=role, is_superuser=role == "admin", is_active=True, access_token="owned", status="1"))
            db.commit()

        def get_scratch_db() -> Iterator[Session]:
            with sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(routes.admin_router, prefix="/api/v1/admin")
        app.dependency_overrides[get_db] = get_scratch_db
        headers = {role: {"Authorization": "Bearer " + auth.admin_manager.create_access_token(data={"sub": f"owned-sandbox-{role}"})} for role in ("admin", "user")}
        with TestClient(app) as http:
            try:
                yield http, headers, sessions, engine
            finally:
                client.reload_provider()
