"""Cairvo Studio. Private inputs are never echoed by validation errors."""

import asyncio
import shutil
from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import get_async_db
from api.db.services import studio_store as store
from api.identity.principal import AuthenticationSource, Principal
from api.media.artwork_pixels import fonts
from api.media.studio_protocol import FPS, SIZES, Commit, Create, Edit, Fork, Id, Key, StudioError
from api.utils.api_utils import async_current_user


class StudioRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                if request.method == "POST" and not request.url.path.endswith("/uploads"):
                    size = 0
                    parts = []
                    async for part in request.stream():
                        size += len(part)
                        if size > 4 * 1024 * 1024:
                            raise StudioError("document_too_large", 413)
                        parts.append(part)

                    async def receive() -> dict[str, Any]:
                        return {"type": "http.request", "body": b"".join(parts), "more_body": False}

                    request = Request(request.scope, receive=receive)
                result = await handler(request)
            except RequestValidationError:
                result = JSONResponse({"detail": "invalid_studio_request"}, status_code=422)
            except StudioError as exc:
                result = JSONResponse({"detail": exc.code}, status_code=exc.status)
            result.headers["Cache-Control"] = "private, no-store"
            result.headers["X-Content-Type-Options"] = "nosniff"
            return result

        return handle


router = APIRouter(prefix="/creative", route_class=StudioRoute)
Database = Annotated[AsyncSession, Depends(get_async_db)]
RequestKey = Annotated[Key, Header(alias="Idempotency-Key")]
Match = Annotated[str | None, Header(alias="If-Match")]


async def _user(db: Database, user: Principal = Depends(async_current_user)) -> store.Actor:
    if user.authentication.source is not AuthenticationSource.WEB_SESSION:
        raise StudioError("interactive_login_required", 403)
    await db.commit()
    return store.Actor(user.tenant_id, user.platform_user_id)


async def _owner(actor: store.Actor = Depends(_user)) -> store.Actor:
    actor.require()
    return actor


Owner = Annotated[store.Actor, Depends(_owner)]


def _ok(data: Any) -> dict[str, Any]:
    return {"code": 0, "message": "success", "data": data}


@router.get("/capabilities")
async def capabilities(actor: store.Actor = Depends(_user)) -> dict[str, Any]:
    if not actor.allowed():
        return _ok({"enabled": False})
    choices = await asyncio.to_thread(fonts)
    return _ok(
        {
            "enabled": True,
            "fps": FPS,
            "formats": SIZES,
            "planner": actor.allowed(True),
            "media": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
            "fonts": [{"key": k, "family": v.family} for k, v in choices.items()],
        }
    )


@router.get("/projects")
async def projects(owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await store.list_projects(db, owner))


@router.post("/projects", status_code=201)
async def create_project(body: Create, key: RequestKey, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await store.create(db, owner, key, body))


@router.get("/projects/{project_id}")
async def snapshot(project_id: Id, response: Response, owner: Owner, db: Database, branch_id: Id | None = None) -> dict[str, Any]:
    data = await store.snapshot(db, owner, project_id, branch_id)
    response.headers["ETag"] = '"' + data["revision"]["id"] + '"'
    return _ok(data)


@router.post("/projects/{project_id}/branches", status_code=201)
async def fork(project_id: Id, body: Fork, key: RequestKey, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await store.fork(db, owner, project_id, key, body))


@router.get("/projects/{project_id}/revisions/{revision_id}")
async def read_revision(project_id: Id, revision_id: Id, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(store.revision_view(await owner.revision(db, project_id, revision_id)))


@router.post("/projects/{project_id}/branches/{branch_id}/preview")
async def preview(project_id: Id, branch_id: Id, body: Edit, owner: Owner, db: Database, match: Match = None) -> dict[str, Any]:
    return _ok(await store.preview(db, owner, project_id, branch_id, match, body))


@router.post("/projects/{project_id}/branches/{branch_id}/commits", status_code=201)
async def apply_change(project_id: Id, branch_id: Id, body: Commit, key: RequestKey, response: Response, owner: Owner, db: Database, match: Match = None) -> dict[str, Any]:
    data = await store.commit(db, owner, project_id, branch_id, match, key, body)
    response.headers["ETag"] = '"' + data["id"] + '"'
    return _ok(data)


@router.get("/projects/{project_id}/assets/{asset_id}/uses")
async def locate(project_id: Id, asset_id: Id, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await store.locate(db, owner, project_id, asset_id))
