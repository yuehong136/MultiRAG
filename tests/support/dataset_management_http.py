"""Dataset metadata/ingestions through real HTTP, auth and isolated PostgreSQL."""

import asyncio
import copy
import errno
import json
import os
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import requests
import sqlalchemy as sa
import uvicorn
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from api.db.db_models import APIToken, Document, Knowledgebase, PipelineOperationLog, Tenant, User, UserTenant, get_async_db
from api.db.services.task_service import GRAPH_RAPTOR_FAKE_DOC_ID
from tests.support.database import scratch_database
from tests.support.event_loop import UVICORN_LOOP
from tests.support.resource_journal import ResourceJournal
from tests.support.uvicorn_runtime import run_server

FIELDS = [{"key": "author", "description": "Author", "enum": ["Alice"], "restrictDefinedValues": True}]

PARSER = {"chunk_token_num": 128, "delimiter": "\n", "raptor": {"use_raptor": True}, "metadata": []}


def sql_state(env: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Independent connection, complete rows, only this fixture's exact IDs."""
    result = {}
    with env["engine"].connect() as db:
        for model, ids in [(Knowledgebase, env["datasets"]), (Document, env["documents"]), (PipelineOperationLog, env["logs"])]:
            result[model.__tablename__] = {row["id"]: dict(row) for row in db.execute(sa.select(model.__table__).where(model.id.in_(ids))).mappings()}
    return result


@pytest.fixture
def management_api(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[dict[str, Any]]:
    with ExitStack() as cleanup:
        journal = ResourceJournal("dataset-management-http")
        evidence = Path(os.environ.get("MULTIRAG_D780_EVIDENCE_DIR", str(tmp_path)))
        journal.event("reserve-evidence", path=str(evidence))
        bootstrapped_engine = cleanup.enter_context(scratch_database(evidence))
        from api.apps import app, manager

        users = [uuid4().hex for _ in range(3)]
        datasets, documents, logs = ([uuid4().hex for _ in range(count)] for count in [3, 3, 5])
        token_names = ["d780-" + uuid4().hex[:15] for _ in users]
        tokens = ["d780-key-" + uuid4().hex for _ in users]
        memberships = [uuid4().hex for _ in range(4)]
        record = {"memberships": memberships, "database": bootstrapped_engine.url.database, "users": users, "datasets": datasets, "documents": documents, "logs": logs, "token_names": token_names}
        evidence = Path(os.environ.get("MULTIRAG_D780_EVIDENCE_DIR", str(tmp_path)))
        evidence.mkdir(parents=True, exist_ok=True)
        record_path = evidence / (users[0] + ".json")
        journal.event("reserve-sql", **record, borrowed="owned scratch database")
        record_path.write_text(json.dumps(record))
        reader = sa.create_engine(bootstrapped_engine.url, poolclass=NullPool)
        cleanup.callback(reader.dispose)

        def remove_rows() -> None:
            with bootstrapped_engine.begin() as db:
                scopes = [(PipelineOperationLog, logs), (Document, documents), (Knowledgebase, datasets), (UserTenant, memberships), (APIToken, token_names), (Tenant, users), (User, users)]
                for model, ids in scopes:
                    column = model.name if model is APIToken else model.id
                    db.execute(sa.delete(model).where(column.in_(ids)))
            # Independent readback after the deletion transaction committed.
            with reader.connect() as db:
                remaining = {}
                for model, ids in scopes:
                    column = model.name if model is APIToken else model.id
                    remaining[model.__tablename__] = db.scalar(sa.select(sa.func.count()).select_from(model).where(column.in_(ids)))
                assert not any(remaining.values()), remaining
            journal.event("sql-cleanup-readback", remaining=remaining)
            record["remaining"] = remaining
            record_path.write_text(json.dumps(record))

        cleanup.callback(remove_rows)
        with Session(bootstrapped_engine) as db:
            for user, name, token, membership in zip(users, token_names, tokens, memberships[:3], strict=True):
                db.add(User(id=user, email=f"{user}@d780.test", nickname="HTTP scratch", password="unused", access_token="active"))
                db.add(Tenant(id=user, name="HTTP scratch", llm_id="", embd_id="", asr_id="", img2txt_id="", parser_ids="naive"))
                db.add(UserTenant(id=membership, tenant_id=user, user_id=user, role="owner", invited_by=user))
                db.add(APIToken(tenant_id=user, token=token, name=name))
            db.add(UserTenant(id=memberships[3], tenant_id=users[0], user_id=users[2], role="admin", invited_by=users[0]))
            for i, (dataset, doc) in enumerate(zip(datasets, documents, strict=True)):
                owner = users[0] if i < 2 else users[1]
                db.add(
                    Knowledgebase(
                        id=dataset,
                        tenant_id=owner,
                        created_by=owner,
                        name="Metadata scratch 2" if i == 1 else "Metadata scratch",
                        embd_id="scratch",
                        parser_id="naive",
                        parser_config=copy.deepcopy(PARSER),
                    )
                )
                db.add(Document(id=doc, kb_id=dataset, created_by=owner, name="source.txt", parser_id="naive", type="txt", parser_config=copy.deepcopy(PARSER)))
            for i, identifier in enumerate(logs):
                db.add(
                    PipelineOperationLog(
                        id=identifier,
                        tenant_id=users[0],
                        kb_id=datasets[0] if i < 4 else datasets[1],
                        document_id=GRAPH_RAPTOR_FAKE_DOC_ID if i != 3 else documents[0],
                        parser_id="naive",
                        document_name="HTTP scratch",
                        document_suffix="txt",
                        document_type="txt",
                        source_from="local",
                        operation_status="success" if i % 2 == 0 else "failed",
                        task_type="GraphRAG",
                        create_date=datetime(2025, 1, i + 1),
                        create_time=1735689600000 + i * 86400000,
                    )
                )
            db.flush()
            # BaseModel's insert hook sets current timestamps. Seed date boundaries
            # with explicit SQL after insertion rather than disabling that hook.
            for i, identifier in enumerate(logs):
                db.execute(
                    sa.update(PipelineOperationLog.__table__).where(PipelineOperationLog.id == identifier).values(create_date=datetime(2025, 1, i + 1), create_time=1735689600000 + i * 86400000)
                )
            db.commit()

        engine = create_async_engine(bootstrapped_engine.url, poolclass=NullPool)
        cleanup.callback(lambda: asyncio.run(engine.dispose()))
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async def scratch_db() -> AsyncIterator[AsyncSession]:
            async with sessions() as db:
                yield db

        monkeypatch.setitem(app.dependency_overrides, get_async_db, scratch_db)
        listener = socket.socket()
        cleanup.callback(listener.close)
        for attempt in range(64):
            port = 20000 + int(uuid4().hex[:8], 16) % 40000
            journal.event("reserve-listener", host="127.0.0.1", port=port, pid=os.getpid(), attempt=attempt)
            with socket.socket() as probe:
                probe.settimeout(0.2)
                probe_errno = probe.connect_ex(("127.0.0.1", port))
            if probe_errno == 0:
                journal.event("borrowed-listener", host="127.0.0.1", port=port, action="preserve-and-reselect")
                continue
            if probe_errno != errno.ECONNREFUSED:
                journal.event("listener-probe-unavailable", host="127.0.0.1", port=port, probe_errno=probe_errno)
                continue
            try:
                listener.bind(("127.0.0.1", port))
            except OSError as error:
                if error.errno != errno.EADDRINUSE:
                    raise
                journal.event("borrowed-listener-bind-race", host="127.0.0.1", port=port, action="preserve-and-reselect")
                continue
            break
        else:
            raise RuntimeError("Could not bind a preregistered dataset HTTP endpoint")
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error", loop=UVICORN_LOOP))
        thread = threading.Thread(target=run_server, args=(server,), kwargs={"sockets": [listener]}, daemon=True)
        env = {
            "engine": bootstrapped_engine,
            "base": f"http://127.0.0.1:{port}",
            "users": users,
            "datasets": datasets,
            "documents": documents,
            "logs": logs,
            "jwt": [manager.create_access_token(data={"sub": user}) for user in users],
            "keys": tokens,
        }
        env["record_path"] = record_path
        record["port"] = port
        record_path.write_text(json.dumps(record))

        def stop_server() -> None:
            server.should_exit = True
            if thread.ident is not None:
                thread.join(timeout=15)
            listener.close()
            assert not thread.is_alive()
            with socket.socket() as client:
                assert client.connect_ex(("127.0.0.1", port)) != 0
            journal.event("listener-cleanup-readback", host="127.0.0.1", port=port, closed=True)
            record["listener_closed"] = True
            record_path.write_text(json.dumps(record))

        cleanup.callback(stop_server)
        thread.start()
        deadline = time.monotonic() + 30
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        yield env


def request_api(env: dict[str, Any], method: str, suffix: str, *, credential: str | None = None, payload: Any = None, params: Any = None) -> requests.Response:
    headers = {"Authorization": f"Bearer {credential}"} if credential else {}
    return requests.request(method, env["base"] + "/api/v1" + suffix, headers=headers, json=payload, params=params, timeout=30)


def metadata_path(env: dict[str, Any], document: bool = False) -> str:
    return f"/datasets/{env['datasets'][0]}" + (f"/documents/{env['documents'][0]}" if document else "") + "/metadata/config"
