"""Explicit host boundary of the pilot: accept, read and follow. Nothing here executes a Run.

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
from fastapi.responses import JSONResponse, Response
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException

from api.db.db_models import get_async_db
from api.run_platform import admission, reading, reservations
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
    unavailable,
)
from api.run_platform.live import Live
from api.run_platform.tickets import Keyring
from api.run_platform.tools import NO_TOOLS, Tools

Authenticate = Callable[[Request, AsyncSession], Awaitable[Access]]
Route = Literal["ticket", "reserve", "reservation", "receipt", "abandon", "read", "message", "interaction", "cancel", "retry", "target", "list", "events", "actions", "stream"]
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
    "target": set(),
    "list": set(),
    "events": set(),
    "actions": set(),
    "stream": set(),
}
_QUERY: dict[Route, set[str]] = {"list": {"agent_id", "before", "limit"}, "events": {"after", "limit"}, "stream": {"after"}}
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
    if b"%" in request.scope.get("raw_path", b"") or request.headers.get("content-encoding") is not None:
        invalid()
    seen: dict[str, str] = {}
    for raw, value in request.scope["headers"]:
        name = raw.decode("latin-1").lower()
        if name in _FORBIDDEN or "_" in name or (name.startswith("run-") and name not in _HEADERS):
            invalid()
        if name in _HEADERS or name in {"authorization", "content-type", "content-length", "transfer-encoding", "host", "origin", "sec-fetch-site", "last-event-id"}:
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


def _query(request: Request, route: Route) -> dict[str, str]:
    found: dict[str, str] = {}
    for part in filter(None, request.scope["query_string"].decode("latin-1").split("&")):
        name, _, value = part.partition("=")
        if name not in _QUERY.get(route, set()) or name in found or not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", value):
            invalid()
        found[name] = value
    return found


def _number(text: str | None, low: int, high: int, default: int) -> int:
    if text is None:
        return default
    if not re.fullmatch(r"[0-9]{1,16}", text) or not low <= int(text) <= high:
        invalid()
    return int(text)


def _cursor(query: dict[str, str], headers: dict[str, str]) -> int:
    """A browser repeats the first address and adds a header, so a difference has no safe meaning."""
    given = {_number(text, 0, 2**53 - 1, 0) for text in (query.get("after"), headers.get("last-event-id")) if text is not None}
    if len(given) > 1:
        raise Refused(400, "CURSOR_CONFLICT")
    return given.pop() if given else 0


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
    query: dict[str, str],
    body: bytes,
) -> Reply:
    try:
        ref = _ID.validate_python(request.path_params["ref"]) if "ref" in request.path_params else None
        run_id = _ID.validate_python(request.path_params["run_id"]) if "run_id" in request.path_params else None
        agent_id = _ID.validate_python(request.path_params.get("agent_id") or query["agent_id"]) if route in {"target", "list"} else ""
        if route in {"receipt", "abandon"}:
            if headers["run-operation"] not in _OPERATIONS:
                invalid()
            operation = _OPERATIONS[headers["run-operation"]]
            ref = ref or _ID.validate_python(headers["run-request-ref"])
    except (KeyError, ValidationError):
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
    if route == "target":
        return Reply(200, await reading.target(db, access, keys.generation, offer, agent_id))
    if route == "list":
        return Reply(200, await reading.runs(db, access, keys.generation, agent_id, before=query.get("before"), limit=_number(query.get("limit"), 1, 100, 20)))
    if route == "events" and run_id:
        after, limit = _cursor(query, {}), _number(query.get("limit"), 1, 200, 100)
        return Reply(200, await reading.events(db, access, keys.generation, run_id, after=after, limit=limit))
    if route == "actions" and run_id:
        return Reply(200, await reading.actions(db, access, keys.generation, run_id))
    invalid()


def _refused(error: Exception, route: Route, *, pending: bool = False) -> Refused:
    if isinstance(error, Refused):
        return error
    # A db driver error may contain SQL, secrets or a command body.
    # Never forward it to a transport, log record, or exception tracer.
    _LOG.warning("Run admission unavailable route=%s type=%s", route, type(error).__name__)
    return Refused(503, "RUN_CONTROL_PLANE_UNAVAILABLE", pending=pending)


async def _authenticated(authenticate: Authenticate, request: Request, db: AsyncSession) -> Access:
    access = await authenticate(request, db)
    if not access.actor_ref or len(access.actor_ref) > 64:
        raise Refused(401, "AUTHENTICATION_REQUIRED")
    return access


def create_admission_app(keyring: Keyring, authenticate: Authenticate, tools: Tools = NO_TOOLS, agents: Collection[str] | None = None, live: Live | None = None) -> FastAPI:
    """Host supplies trust roots, authentication, declared tools, the Agents of its pilot and who feeds the streams."""
    offer = Offer(tools, agents)
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)

    @app.exception_handler(HTTPException)
    async def route_error(request: Request, error: HTTPException) -> JSONResponse:
        return _response(Refused(error.status_code, "RUN_REQUEST_INVALID").reply())

    def register(method: str, path: str, route: Route) -> None:
        async def handle(request: Request, db: AsyncSession = Depends(get_async_db)) -> JSONResponse:
            pending = False
            try:
                headers, query = _headers(request, route), _query(request, route)
                raw = await _body(request, route)
                if method == "GET" or route == "ticket":
                    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                else:
                    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
                await db.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
                access = await _authenticated(authenticate, request, db)
                pending = method == "POST" and route != "ticket"
                reply = await _dispatch(db, keyring, offer, access, request, route, headers, query, raw)
                # Fail serialization before, and emit success only after, commit.
                response = _response(reply)
                await db.commit()
                return response
            except Exception as error:
                reply = _refused(error, route, pending=pending).reply()
            try:
                await db.rollback()
            except Exception:
                _LOG.warning("Run admission transaction cleanup failed route=%s", route)
            return _response(reply)

        app.add_api_route(ROOT + path, handle, methods=[method], name="run_" + route)

    async def follow(request: Request) -> Response:
        """It outlives any transaction, so it does not share the session of the other routes."""
        try:
            headers, query = _headers(request, "stream"), _query(request, "stream")
            await _body(request, "stream")
            if live is None:
                unavailable()
            run_id = _ID.validate_python(request.path_params["run_id"])
            return await live.open(run_id, _cursor(query, headers), lambda db: _authenticated(authenticate, request, db))
        except ValidationError:
            return _response(Refused(400, "RUN_REQUEST_INVALID").reply())
        except Exception as error:
            return _response(_refused(error, "stream").reply())

    register("POST", "/reservation-tickets", "ticket")
    register("POST", "/request-keys", "reserve")
    register("GET", "/request-keys/receipt", "reservation")
    register("GET", "/receipt", "receipt")
    register("POST", "/request-keys/{ref}:abandon", "abandon")
    register("POST", "", "message")
    register("POST", "/{run_id}/interactions", "interaction")
    register("POST", "/{run_id}:cancel", "cancel")
    register("POST", "/{run_id}:retry", "retry")
    register("GET", "", "list")
    register("GET", "/targets/{agent_id}", "target")
    register("GET", "/{run_id}/events", "events")
    register("GET", "/{run_id}/actions", "actions")
    app.add_api_route(ROOT + "/{run_id}/stream", follow, methods=["GET"], name="run_stream")
    register("GET", "/{run_id}", "read")
    return app
