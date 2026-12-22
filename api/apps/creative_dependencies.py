"""Session, transport and bounded request handling shared by Studio and team review."""

import asyncio
import shutil
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Annotated, Any, BinaryIO

from fastapi import Depends, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from api.db.db_models import get_async_db
from api.db.services import studio_store as store
from api.db.services import studio_team as team
from api.identity.principal import AuthenticationSource, Principal
from api.media import studio_frame_layers as plates
from api.media.artwork_pixels import fonts
from api.media.studio_codec import MAX_UPLOAD
from api.media.studio_collaboration import Secret
from api.media.studio_protocol import FPS, MAX_FRAMES, SIZES, Format, Id, Key, StudioError
from api.utils.api_utils import async_current_user


async def editor_options() -> dict[str, Any]:
    """Canvas geometry and imports follow the installed codecs, independent of model access."""
    choices = await asyncio.to_thread(fonts)
    return {
        "enabled": True,
        "fps": FPS,
        "formats": SIZES,
        "pivots": True,
        "performance": "performance/1",
        "frame_layers": plates.KIT,
        "media": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
        "fonts": [{"key": k, "family": v.family} for k, v in choices.items()],
    }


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


Interactive = Annotated[store.Actor, Depends(_user)]
CheckoutProof = Annotated[Secret | None, Header(alias="X-Studio-Checkout")]


@asynccontextmanager
async def media_form(request: Request) -> AsyncIterator[UploadFile]:
    length = request.headers.get("content-length", "")
    if not length.isdecimal() or len(length) > 10 or int(length) > MAX_UPLOAD + 65536:
        raise StudioError("media_too_large", 413)
    async with request.form(max_files=1, max_fields=0, max_part_size=MAX_UPLOAD) as fields:
        file = fields.get("file")
        if not isinstance(file, UploadFile):
            raise StudioError("invalid_media")
        yield file


@asynccontextmanager
async def layer_form(request: Request, gate: Format, frame: int, language: plates.Language) -> AsyncIterator[plates.FrameLayers]:
    length = request.headers.get("content-length", "")
    if not length.isdecimal() or len(length) > 10 or int(length) > plates.LIMIT * len(plates.NAMES) + 65536:
        raise StudioError("frame_too_large", 413)
    if not 0 <= frame < MAX_FRAMES:
        raise StudioError("invalid_media")
    planes: dict[str, BinaryIO] = {}
    async with request.form(max_files=len(plates.NAMES), max_fields=0, max_part_size=plates.LIMIT) as fields:
        for key, file in fields.multi_items():
            if key != "file" or not isinstance(file, UploadFile) or not file.filename or file.content_type != "image/png":
                raise StudioError("invalid_media")
            part = file.filename.removesuffix(".png")
            if part not in plates.NAMES or part in planes or file.filename != part + ".png":
                raise StudioError("invalid_media")
            if not file.size or file.size > plates.LIMIT:
                raise StudioError("frame_too_large", 413)
            planes[part] = file.file
        if not planes:
            raise StudioError("invalid_media")
        yield plates.FrameLayers(gate, frame, language, {part: planes[part] for part in plates.NAMES if part in planes})


async def _read(project_id: Id, branch_id: Id, db: Database, user: Interactive) -> team.Access:
    return await team.access(db, user, project_id, branch_id)


async def _write(project_id: Id, branch_id: Id, db: Database, user: Interactive) -> team.Access:
    return await team.access(db, user, project_id, branch_id, write=True)


Reader = Annotated[team.Access, Depends(_read)]
Writer = Annotated[team.Access, Depends(_write)]
