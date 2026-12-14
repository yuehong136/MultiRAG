"""Registered rerank/retrieval HTTP environment: scratch PostgreSQL, real auth and routes, controlled provider IO."""

import asyncio
import errno
import hashlib
import json
import os
import secrets
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
import uvicorn
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from api.db.db_models import APIToken, Knowledgebase, Tenant, TenantModel, TenantModelProvider, User, UserTenant, get_async_db, get_db
from api.db.joint_services import tenant_model_service as models
from api.db.services.tenant_llm_service import TenantLLMService
from common import resources
from tests.support.database import scratch_database
from tests.support.event_loop import UVICORN_LOOP
from tests.support.registered_model import register_model
from tests.support.resource_journal import ResourceJournal


def input_hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def record_http_input(journal: ResourceJournal, method: str, url: str, body: Any, headers: Any) -> None:
    journal.event("reserve-http-input", method=method.upper(), url=url, input_sha256=input_hash({"method": method.upper(), "url": url, "json": body, "headers": headers}))


@pytest.fixture
def rerank_api(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, postgres_service: None) -> Iterator[dict[str, Any]]:
    # This database-only contract owns its signer and controlled retrieval boundary.
    # It must also work after another test imported the cached application.
    monkeypatch.setitem(resources._state, "secret_key", "rerank-auth-contract-signer")
    from api.apps import app
    from api.apps.restful_apis import bot as session
    from api.apps.restful_apis import chunk as doc
    from api.apps.services import dataset_search_service
    from api.db import db_models

    evidence = Path(os.environ.get("RERANK_AUTH_EVIDENCE", str(tmp_path)))
    with scratch_database(evidence) as engine, ExitStack() as cleanup:
        journal = ResourceJournal("rerank-auth-http")
        owners = {key: uuid4().hex for key in ("caller", "shared", "foreign")}
        ids = {key: uuid4().hex for key in ("own", "shared", "foreign", "incompatible")}
        membership_ids = {key: uuid4().hex for key in (*owners, "shared_member")}
        token, beta = uuid4().hex, uuid4().hex
        manifest: dict[str, Any] = {
            "database": engine.url.database,
            "database_host": engine.url.host,
            "database_port": engine.url.port,
            "database_role": engine.url.username,
            "pid": os.getpid(),
            "dataset_ids": ids,
            "owner_ids": owners,
            "containers": [],
            "buckets": [],
            "indexes": [],
            "redis_keys": [],
            "port": None,
        }
        manifest_path = evidence / f"{engine.url.database}.http.json"
        sql_inputs = {
            "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "owners": owners,
            "datasets": ids,
            "memberships": membership_ids,
            "model_candidates": [{"tenant_id": owner, "factory": "OpenAI", "model_name": kind, "model_type": kind} for owner in owners.values() for kind in ("embedding", "rerank")],
            "api_token": {"tenant_id": owners["caller"], "token_sha256": hashlib.sha256(token.encode()).hexdigest(), "beta_sha256": hashlib.sha256(beta.encode()).hexdigest()},
        }
        journal.event(
            "reserve-rerank-auth-sql",
            database=engine.url.database,
            host=engine.url.host,
            port=engine.url.port,
            role=engine.url.username,
            resources=sql_inputs,
            input_sha256=input_hash(sql_inputs),
            evidence=str(manifest_path),
        )
        with engine.connect() as reader:
            identity = reader.execute(sa.text("SELECT current_database(), current_user, inet_server_addr()::text, inet_server_port()")).one()
        journal.event("sql-database-endpoint", database=identity[0], role=identity[1], address=identity[2], port=identity[3])

        def save() -> None:
            manifest_path.write_text(json.dumps(manifest, indent=2))
            manifest_path.chmod(0o600)

        cleanup.callback(save)
        save()
        with Session(engine) as db:
            embeddings = {}
            for key, owner in owners.items():
                db.add(User(id=owner, email=f"{owner}@rerank.test", nickname="Rerank auth", password="unused", access_token="active"))
                db.add(Tenant(id=owner, name="Rerank auth", llm_id="", embd_id="embedding", asr_id="", img2txt_id="", parser_ids="naive"))
                db.add(UserTenant(id=membership_ids[key], user_id=owner, tenant_id=owner, role="owner", invited_by=owner))
                embeddings[owner] = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="embedding", model_types=("embedding",), api_key="controlled-provider-key").id
            db.add(UserTenant(id=membership_ids["shared_member"], user_id=owners["caller"], tenant_id=owners["shared"], role="normal", invited_by=owners["shared"]))
            for name, identifier in ids.items():
                owner = owners[{"own": "caller", "incompatible": "shared"}.get(name, name)]
                embedding_id = (
                    register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="different", model_types=("embedding",), api_key="controlled-provider-key").id
                    if name == "incompatible"
                    else embeddings[owner]
                )
                db.add(Knowledgebase(id=identifier, tenant_id=owner, created_by=owner, name=name, permission="team", embd_id=embedding_id, tenant_embd_id=embedding_id, parser_config={}))
            db.add(APIToken(tenant_id=owners["caller"], token=token, beta=beta, name="rerank-auth"))
            registrations = {
                key: register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="rerank", model_types=("rerank",), api_key="controlled-provider-key") for key, owner in owners.items()
            }
            db.commit()
            model_ids = {key: row.id for key, row in registrations.items()}
        manifest["model_ids"] = model_ids
        with Session(engine) as reader:
            stored_models = dict(
                reader.execute(
                    sa.select(TenantModelProvider.tenant_id, TenantModel.id)
                    .join(TenantModel, TenantModel.provider_id == TenantModelProvider.id)
                    .where(TenantModelProvider.tenant_id.in_(list(owners.values())), TenantModel.model_name == "rerank")
                ).all()
            )
        assert model_ids == {key: stored_models[owner] for key, owner in owners.items()}
        journal.event("sql-model-identities-readback", database=engine.url.database, model_ids=model_ids)
        save()

        async_engine = create_async_engine(engine.url, poolclass=NullPool)
        cleanup.callback(lambda: asyncio.run(async_engine.dispose()))
        sessions = async_sessionmaker(async_engine, expire_on_commit=False)

        async def async_db() -> AsyncIterator[AsyncSession]:
            async with sessions() as db:
                yield db

        def sync_db() -> Iterator[Session]:
            with Session(engine) as db:
                yield db

        monkeypatch.setitem(app.dependency_overrides, get_async_db, async_db)
        monkeypatch.setitem(app.dependency_overrides, get_db, sync_db)
        cleanup.callback(app.dependency_overrides.clear)
        monkeypatch.setattr(db_models, "SessionLocal", sa.orm.sessionmaker(engine, expire_on_commit=False))
        # Unchanged legacy embedding/name factories open short sessions. Point
        # those at scratch; the new rerank path must use its request session.
        from contextlib import contextmanager

        monkeypatch.setattr(models, "db_connection", contextmanager(sync_db))
        decoded = Mock(wraps=TenantLLMService.resolve_model_config)
        monkeypatch.setattr(TenantLLMService, "resolve_model_config", decoded)
        providers = Mock(return_value=SimpleNamespace())
        monkeypatch.setattr(TenantLLMService, "model_instance", providers)
        fetch = AsyncMock(return_value={"total": 0, "chunks": [], "doc_aggs": []})
        monkeypatch.setitem(resources._state, "retriever", SimpleNamespace(retrieval=fetch, retrieval_by_children=lambda chunks, *_: chunks))
        for module, name in ((doc, "label_question"), (session, "_label_question_with_conn"), (dataset_search_service, "label_question")):
            monkeypatch.setattr(module, name, lambda *_: {})
        translation, metadata, schedule = AsyncMock(), AsyncMock(), Mock()
        for module in (doc, session, dataset_search_service):
            monkeypatch.setattr(module, "cross_languages", translation)
            monkeypatch.setattr(module, "apply_meta_data_filter", metadata)
        from api.db.services import task_service

        monkeypatch.setattr(task_service, "queue_tasks", schedule)
        # Request-time SQL mutation monitoring, independent of provider spies.
        writes: list[str] = []

        def capture_write(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool) -> None:
            verb = statement.lstrip().split()[0].upper()
            if verb in {"INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER", "TRUNCATE"}:
                writes.append(verb)

        for target in (engine, async_engine.sync_engine):
            sa.event.listen(target, "before_cursor_execute", capture_write)
        listener: socket.socket | None = None
        for _ in range(32):
            address = ("127.0.0.1", 20000 + secrets.randbelow(40000))
            journal.event("reserve-listener-before-bind", host=address[0], port=address[1])
            candidate = socket.socket()
            try:
                candidate.bind(address)
            except OSError as error:
                candidate.close()
                journal.event("listener-bind-failed", host=address[0], port=address[1], errno=error.errno, socket_closed=candidate.fileno() == -1)
                if error.errno != errno.EADDRINUSE:
                    raise
                continue
            listener = candidate
            break
        assert listener is not None, "Could not reserve rerank authorization listener"
        cleanup.callback(listener.close)
        manifest["port"] = listener.getsockname()[1]
        journal.event("listener-bound", host="127.0.0.1", port=manifest["port"])
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error", loop=UVICORN_LOOP))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, name="rerank-auth-http", daemon=True)

        def stop() -> None:
            server.should_exit = True
            if thread.ident is not None:
                thread.join(timeout=15)
            listener.close()
            thread_absent = not thread.is_alive()
            journal.event("server-thread-cleanup-readback", thread_id=thread.ident, absent=thread_absent)
            assert not thread.is_alive()
            with socket.socket() as client:
                client.settimeout(1)
                listener_absent = client.connect_ex(("127.0.0.1", manifest["port"])) != 0
                journal.event("listener-cleanup-readback", host="127.0.0.1", port=manifest["port"], absent=listener_absent)
                assert client.connect_ex(("127.0.0.1", manifest["port"])) != 0
            manifest["listener_closed"] = True

        cleanup.callback(stop)
        save()
        journal.event("reserve-server-thread-before-start", name=thread.name, pid=os.getpid(), host="127.0.0.1", port=manifest["port"])
        thread.start()
        journal.event("server-thread-started", thread_id=thread.ident)
        deadline = time.monotonic() + 30
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        yield {
            "base": f"http://127.0.0.1:{manifest['port']}",
            "token": token,
            "beta": beta,
            "ids": ids,
            "owners": owners,
            "model_ids": model_ids,
            "engine": engine,
            "decoded": decoded,
            "providers": providers,
            "fetch": fetch,
            "translation": translation,
            "metadata": metadata,
            "schedule": schedule,
            "writes": writes,
            "evidence": evidence,
            "journal": journal,
        }
        manifest["writes"] = writes
        assert not writes
