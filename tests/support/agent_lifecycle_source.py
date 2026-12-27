"""Isolated HTTP and SQL fixtures for agent and system API contracts."""

import asyncio
import json
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from api.db.db_models import Tenant, User, UserTenant, get_async_db, get_db
from core.utils.redis_conn import REDIS_CONN
from tests.support.database import scratch_database


@pytest.fixture
def evidence(tmp_path: Path) -> Path:
    path = Path(os.environ.get("B_EVIDENCE", str(tmp_path)))
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture
def source_env(evidence: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    from api import apps
    from api.db import db_models

    with scratch_database(evidence / "resources") as engine:
        sessions = sessionmaker(engine, expire_on_commit=False)
        async_engine = create_async_engine(engine.url, poolclass=NullPool)
        async_sessions = async_sessionmaker(async_engine, expire_on_commit=False)
        identifiers = [uuid4().hex for _ in range(3)]
        (evidence / "identifiers.json").write_text(json.dumps({"owners": identifiers, "database": engine.url.database, "Redis": [f"*{key}*" for key in identifiers]}))
        with sessions() as db:
            for owner in identifiers:
                db.add(User(id=owner, email=f"{owner}@lifecycle.example.com", nickname="Lifecycle", password="unused", access_token="active"))
                db.add(Tenant(id=owner, name="Lifecycle", llm_id="", embd_id="", asr_id="", img2txt_id="", parser_ids="naive"))
                db.add(UserTenant(id=uuid4().hex, user_id=owner, tenant_id=owner, role="owner", invited_by=owner))
            db.commit()

        closed_sessions: list[bool] = []

        def db_dependency() -> Iterator[Session]:
            with sessions() as db:
                try:
                    yield db
                finally:
                    db.expire_all()
                    closed_sessions.append(True)

        async def async_dependency() -> AsyncIterator[AsyncSession]:
            async with async_sessions() as db:
                try:
                    yield db
                finally:
                    db.expire_all()
                    closed_sessions.append(True)

        monkeypatch.setattr(apps, "SessionLocal", sessions)
        monkeypatch.setattr(db_models, "SessionLocal", sessions)
        monkeypatch.setattr(db_models, "async_session_factory", async_sessions)
        monkeypatch.setitem(apps.app.dependency_overrides, get_db, db_dependency)
        monkeypatch.setitem(apps.app.dependency_overrides, get_async_db, async_dependency)
        client = TestClient(apps.app)
        tokens = [apps.manager.create_access_token(data={"sub": owner}) for owner in identifiers]
        client.headers["Authorization"] = f"Bearer {tokens[0]}"
        env = {"engine": engine, "sessions": sessions, "client": client, "owners": identifiers, "tokens": tokens, "canvas_ids": [], "closed_sessions": closed_sessions}
        try:
            yield env
        finally:
            client.close()
            asyncio.run(async_engine.dispose())
            redis = REDIS_CONN.REDIS
            assert redis is not None
            for identifier in [*identifiers, *env["canvas_ids"]]:
                keys = list(redis.scan_iter(match=f"*{identifier}*"))
                if keys:
                    redis.delete(*keys)
                assert not list(redis.scan_iter(match=f"*{identifier}*"))
            (evidence / "redis-cleanup.json").write_text(json.dumps({"identifiers": [*identifiers, *env["canvas_ids"]], "absent": True}))
