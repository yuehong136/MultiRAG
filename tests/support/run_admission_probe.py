"""Spawn-only, loopback ASGI host for admission tests. No business worker."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import socket
import sys
from contextlib import redirect_stderr, redirect_stdout
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any
from unittest.mock import patch


def serve(pipe: Connection, options: dict[str, Any], hold: Any, observed: Any, log_file: Path) -> None:
    with log_file.open("w", encoding="utf-8") as stream, redirect_stderr(stream), redirect_stdout(stream):
        try:
            _serve(pipe, options, hold, observed)
        except BaseException as exc:
            print("probe failed", type(exc).__name__, file=sys.stderr, flush=True)
            raise


def _serve(pipe: Connection, options: dict[str, Any], hold: Any, observed: Any) -> None:
    import pytest_socket

    pytest_socket.enable_socket()
    pytest_socket.socket_allow_hosts(["127.0.0.1", "::1", "localhost"], allow_unix_socket=True)
    from common import resources, settings

    # No unrelated application lifespan or storage clients.
    resources._state.update(secret_key=options["jwt"], doc_store=object(), msg_store=object(), storage=object(), retriever=object(), kg_retriever=object())
    settings.init_settings = lambda: None

    import sqlalchemy as sa
    import uvicorn
    from cryptography.fernet import Fernet
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from starlette.types import Message, Receive, Scope, Send

    from api.apps import app as default_app
    from api.apps import create_session_token
    from api.apps.restful_apis.agent_api import set_session
    from api.db import db_models
    from api.db.services.canvas_run_access import authenticate_web
    from api.identity.principal import Principal
    from api.run_platform.access import Access, Action, Resource
    from api.run_platform.http import create_admission_app
    from api.run_platform.tickets import KeyMaterial, Keyring
    from tests.support.uvicorn_runtime import run_server

    url = sa.make_url(options["url"])
    assert str(url.database).startswith("multirag_test_") and url.host in {"localhost", "127.0.0.1", "::1"}
    engine = create_async_engine(url, hide_parameters=True, connect_args={"application_name": options["name"]})

    attach_clock(engine, options["shift"])

    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def grant(db: AsyncSession, role: str, resource: Resource, lock: bool) -> bool:
        if not resource.run_id:
            return False
        text = "SELECT active FROM test_controls WHERE role=:role AND tenant_id=:tenant AND agent=:agent"
        query = sa.text(text + (" FOR SHARE" if lock else ""))
        return bool(await db.scalar(query, {"role": role, "tenant": resource.tenant_id, "agent": resource.agent_id}))

    async def admin(db: AsyncSession, principal: Principal, resource: Resource, lock: bool) -> bool:
        return principal.platform_user_id == options["admin"] and await grant(db, "admin", resource, lock)

    async def authenticate(request: Request, db: AsyncSession) -> Access:
        # Only the test workload verifier is synthetic. It has a distinct
        # source but deliberately uses the same subject spelling as the owner.
        if hmac.compare_digest(request.headers["authorization"], "Bearer " + options["service"]):

            async def policy(session: AsyncSession, resource: Resource, action: Action, lock: bool) -> bool:
                return action == "cancel" and await grant(session, "service", resource, lock)

            return Access(hashlib.sha256(("workload:cancel:" + options["owner"]).encode()).hexdigest(), policy)
        return await authenticate_web(request, db, cancel_grant=admin)

    ring = Keyring(
        options["generation"], options["current"], {name: KeyMaterial(Fernet(box), mac) for name, (box, mac) in options["keys"].items()}, canonical_version=1 if options["current"] == "v1" else 2
    )
    app = create_admission_app(ring, authenticate, options["tools"])
    # Use the actual legacy endpoint only to produce a v1 frozen session for
    # import controls. These paths are not installed by create_admission_app.
    assert all(getattr(route, "path", "").startswith("/api/v2/runs") for route in app.routes)
    assert not any(getattr(route, "path", "").startswith("/api/v2/runs") for route in default_app.routes)
    app.add_api_route("/api/v1/agents/{canvas_id}/sessions", set_session, methods=["POST"])

    async def wire(scope: Scope, receive: Receive, send: Send) -> None:
        async def before_ack(message: Message) -> None:
            if message["type"] == "http.response.start" and not hold.is_set():
                observed.set()
                assert await asyncio.to_thread(hold.wait, 15)
            await send(message)

        await app(scope, receive, before_ack)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        tokens = {role: create_session_token(uid, marker=marker) for role, (uid, marker) in options["people"].items()}
        tokens["service"] = options["service"]
        pipe.send((listener.getsockname()[1], tokens))
        pipe.close()
        # Async psycopg cannot run on the Proactor loop Uvicorn picks on Windows.
        loop = "asyncio:SelectorEventLoop" if sys.platform == "win32" else "auto"
        server = uvicorn.Server(uvicorn.Config(wire, loop=loop, lifespan="off", access_log=False, log_level="error", proxy_headers=False))
        # Preserve the actual request dependency and rollback path. Change
        # only the session factory's engine in this isolated child process.
        with patch.object(db_models, "async_session_factory", sessions):
            run_server(server, sockets=[listener])


def attach_clock(engine: Any, shift: Any) -> None:
    import sqlalchemy as sa

    # UTC and accelerated expiry cases opt in to a clock offset. Row locks, queries,
    # triggers and instantaneous clock sampling all remain PostgreSQL's.
    @sa.event.listens_for(engine.sync_engine, "before_cursor_execute", retval=True)
    def utc_fixture(conn: Any, cursor: Any, statement: str, params: Any, context: Any, many: bool) -> tuple[str, Any]:
        offset = int(shift.value)
        if offset:
            statement = statement.replace("clock_timestamp()", f"(clock_timestamp() + make_interval(secs => {offset}))")
        return statement, params
