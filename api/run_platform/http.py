"""Explicit host boundary for the isolated, no-dispatch admission pilot.

This module is deliberately not an api.apps auto-discovered router.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Collection
from typing import Literal, get_args
from urllib.parse import urlsplit

import sqlalchemy as sa
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException

from api.db.db_models import get_async_db
from api.run_platform import admission, reservations
from api.run_platform.access import Access
from api.run_platform.admission import Offer
from api.run_platform.commands import (
    MAX_REQUEST_BYTES,
    ROOT,
    CancelRun,
    Command,
    CreateRun,
    Identifier,
    Operation,
    Refused,
    Reply,
    RetryRun,
    SubmitInteraction,
    binding_from,
    decode,
    invalid,
)
from api.run_platform.tickets import Keyring
from api.run_platform.tools import NO_TOOLS, Tools

Authenticate = Callable[[Request, AsyncSession], Awaitable[Access]]
Route = Literal["ticket", "reserve", "reservation", "receipt", "abandon", "read", "message", "interaction", "cancel", "retry"]
_ID = TypeAdapter(Identifier)
_OPERATIONS: dict[str, Operation] = {op: op for op in get_args(Operation)}
_HEADERS = {"idempotency-key", "run-reservation", "run-request-ref", "run-operation"}
_REQUIRED: dict[Route, set[str]] = {
    "ticket": set(),
    "reserve": {"idempotency-key"},
    "reservation": {"run-reservation"},
    "receipt": {"run-request-ref", "run-operation"},
    "abandon": {"run-operation"},
    "read": set(),
    "message": {"idempotency-key"},
    "interaction": {"idempotency-key"},
    "cancel": {"idempotency-key"},
    "retry": {"idempotency-key"},
}
_FORBIDDEN = {"cookie", "x-api-key", "api-key", "proxy-authorization", "x-access-token", "x-forwarded-authorization", "access-token", "run-request-key"}
_COMMANDS: dict[Route, type[Command]] = {"message": CreateRun, "interaction": SubmitInteraction, "cancel": CancelRun, "retry": RetryRun}
_LOG = logging.getLogger(__name__)


def _same_origin(seen: dict[str, str]) -> bool:
    """A page of this very site, or a client that is no browser. The rule of ``http.CrossOriginProtection`` in Go."""
    if (site := seen.get("sec-fetch-site")) is not None:
        return site == "same-origin"
    if "origin" not in seen:
        return True
    try:
        place = urlsplit(seen["origin"]).netloc.lower()
    except ValueError:
        return False
    return bool(place) and place == seen.get("host", "").lower()


def _headers(request: Request, route: Route) -> dict[str, str]:
    if request.scope["query_string"] or b"%" in request.scope.get("raw_path", b"") or request.headers.get("content-encoding") is not None:
        invalid()
    seen: dict[str, str] = {}
    for raw, value in request.scope["headers"]:
        name = raw.decode("latin-1").lower()
        if name in _FORBIDDEN or "_" in name or (name.startswith("run-") and name not in _HEADERS):
            invalid()
        if name in _HEADERS or name in {"authorization", "content-type", "content-length", "transfer-encoding", "host", "origin", "sec-fetch-site"}:
            if name in seen or b"," in value:
                invalid()
            seen[name] = value.decode("latin-1")
    if not _same_origin(seen):
        invalid()
    if not re.fullmatch(r"(?i:Bearer) [a-zA-Z0-9._~+/-]{1,8192}={0,2}", seen.get("authorization", "")):
        raise Refused(401, "AUTHENTICATION_REQUIRED")
    if seen.keys() & _HEADERS != _REQUIRED[route] or any(len(seen[k]) > 2048 or not re.fullmatch(r"[-a-zA-Z0-9._]{1,2048}={0,2}", seen[k]) for k in _REQUIRED[route]):
        invalid()
    if "content-length" in seen:
        length = seen["content-length"]
        if "transfer-encoding" in seen or not re.fullmatch(r"[0-9]{1,8}", length) or int(length) > MAX_REQUEST_BYTES:
            invalid()
    if "transfer-encoding" in seen and seen["transfer-encoding"].lower() != "chunked":
        invalid()
    if route == "reserve" or route in _COMMANDS:
        if not re.fullmatch(r"application/json(?:\s*;\s*charset=utf-8)?", seen.get("content-type", ""), re.IGNORECASE):
            invalid()
    return seen


async def _body(request: Request, route: Route) -> bytes:
    result = bytearray()
    limit = MAX_REQUEST_BYTES if route == "reserve" or route in _COMMANDS else 0
    async for part in request.stream():
        if len(result) + len(part) > limit:
            invalid()
        result.extend(part)
    if "content-length" in request.headers and len(result) != int(request.headers["content-length"]):
        invalid()
    return bytes(result)


def _response(reply: Reply) -> JSONResponse:
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}
    if reply.location:
        headers["Location"] = reply.location
    if reply.status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(reply.body.model_dump(mode="json", exclude_none=True), status_code=reply.status, headers=headers)


async def _dispatch(
    db: AsyncSession,
    keys: Keyring,
    offer: Offer,
    access: Access,
    request: Request,
    route: Route,
    headers: dict[str, str],
    body: bytes,
) -> Reply:
    try:
        ref = _ID.validate_python(request.path_params["ref"]) if "ref" in request.path_params else None
        run_id = _ID.validate_python(request.path_params["run_id"]) if "run_id" in request.path_params else None
        if route in {"receipt", "abandon"}:
            if headers["run-operation"] not in _OPERATIONS:
                invalid()
            operation = _OPERATIONS[headers["run-operation"]]
            ref = ref or _ID.validate_python(headers["run-request-ref"])
    except ValidationError:
        invalid()
    if route in _COMMANDS:
        try:
            command = _COMMANDS[route].model_validate(decode(body))
        except (ValidationError, Refused):
            if route == "cancel" and run_id:
                await admission.require_cancel_access(db, keys, access, headers["idempotency-key"], run_id)
            invalid()
        return await admission.consume(db, keys, access, headers["idempotency-key"], run_id, command, offer)
    if route == "ticket":
        return await reservations.issue_ticket(db, keys, access)
    if route == "reserve":
        return await reservations.reserve(db, keys, access, headers["idempotency-key"], binding_from(decode(body)))
    if route == "reservation":
        return await reservations.lookup_ticket(db, keys, access, headers["run-reservation"])
    if route in {"receipt", "abandon"} and ref:
        return await reservations.lookup_ref(db, keys, access, ref, operation, abandon=route == "abandon")
    if route == "read" and run_id:
        return await admission.read(db, keys, access, run_id)
    invalid()


def create_admission_app(keyring: Keyring, authenticate: Authenticate, tools: Tools = NO_TOOLS, agents: Collection[str] | None = None) -> FastAPI:
    """Host supplies trust roots, authentication, declared tools and the Agents of its pilot."""
    offer = Offer(tools, agents)
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)

    @app.exception_handler(HTTPException)
    async def route_error(request: Request, error: HTTPException) -> JSONResponse:
        return _response(Refused(error.status_code, "RUN_REQUEST_INVALID").reply())

    def register(method: str, path: str, route: Route) -> None:
        async def handle(request: Request, db: AsyncSession = Depends(get_async_db)) -> JSONResponse:
            pending = False
            try:
                headers = _headers(request, route)
                raw = await _body(request, route)
                if method == "GET" or route == "ticket":
                    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                else:
                    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
                await db.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
                access = await authenticate(request, db)
                if not access.actor_ref or len(access.actor_ref) > 64:
                    raise Refused(401, "AUTHENTICATION_REQUIRED")
                pending = method == "POST" and route != "ticket"
                reply = await _dispatch(db, keyring, offer, access, request, route, headers, raw)
                # Fail serialization before, and emit success only after, commit.
                response = _response(reply)
                await db.commit()
                return response
            except Refused as failure:
                reply = failure.reply()
            except Exception as exc:
                # A db driver error may contain SQL, secrets or a command body.
                # Never forward it to a transport, log record, or exception tracer.
                reply = Refused(503, "RUN_CONTROL_PLANE_UNAVAILABLE", pending=pending).reply()
                _LOG.warning("Run admission unavailable route=%s type=%s", route, type(exc).__name__)
            try:
                await db.rollback()
            except Exception:
                _LOG.warning("Run admission transaction cleanup failed route=%s", route)
            return _response(reply)

        app.add_api_route(ROOT + path, handle, methods=[method], name="run_" + route)

    register("POST", "/reservation-tickets", "ticket")
    register("POST", "/request-keys", "reserve")
    register("GET", "/request-keys/receipt", "reservation")
    register("GET", "/receipt", "receipt")
    register("POST", "/request-keys/{ref}:abandon", "abandon")
    register("POST", "", "message")
    register("POST", "/{run_id}/interactions", "interaction")
    register("POST", "/{run_id}:cancel", "cancel")
    register("POST", "/{run_id}:retry", "retry")
    register("GET", "/{run_id}", "read")
    return app
