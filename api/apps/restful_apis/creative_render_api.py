"""Explicit owner-only operation, separate from discovery, guidance, activation and MCP."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from fastapi import APIRouter, Response

from agent.sandbox.studio.protocol import MEDIA, ProviderError
from api.apps.creative_dependencies import Database, Match, Owner, RequestKey, StudioRoute, _ok
from api.db.services.studio_render import Choice, Keep, Start, Target
from api.media.studio_protocol import Id, StudioError
from api.skills.schemas import SkillError

router = APIRouter(prefix="/creative/projects/{pid}/branches/{bid}/skill-renders", route_class=StudioRoute)


@contextmanager
def errors() -> Iterator[None]:
    try:
        yield
    except SkillError:
        raise StudioError("render_skill_changed", 409) from None
    except ProviderError as e:
        mapping = {
            403: "render_skill_changed",
            404: "render_not_found",
            409: "render_approval_changed",
            410: "render_expired",
            413: "document_too_large",
            422: "invalid_studio_request",
            429: "render_busy",
        }
        raise StudioError(mapping.get(e.status, "render_offline"), e.status) from None


@router.get("")
async def render_catalog(pid: Id, bid: Id, owner: Owner, db: Database) -> dict[str, Any]:
    with errors():
        return _ok(await Target(owner, pid, bid).catalog(db))


@router.post("/preview")
async def render_preview(pid: Id, bid: Id, body: Choice, key: RequestKey, owner: Owner, db: Database, match: Match = None) -> dict[str, Any]:
    with errors():
        return _ok(await Target(owner, pid, bid).prepare(db, body, key, match))


@router.post("", status_code=202)
async def render_launch(pid: Id, bid: Id, body: Start, key: RequestKey, owner: Owner, db: Database, match: Match = None) -> dict[str, Any]:
    with errors():
        return _ok(await Target(owner, pid, bid).prepare(db, body, key, match))


@router.get("/{rid}")
async def render_receipt(pid: Id, bid: Id, rid: Id, owner: Owner, db: Database) -> dict[str, Any]:
    with errors():
        return _ok(await Target(owner, pid, bid).read(db, rid))


@router.post("/{rid}/cancel")
async def render_cancel(pid: Id, bid: Id, rid: Id, owner: Owner, db: Database) -> dict[str, Any]:
    with errors():
        return _ok(await Target(owner, pid, bid).read(db, rid, cancel=True))


@router.get("/{rid}/content")
async def render_content(pid: Id, bid: Id, rid: Id, owner: Owner, db: Database) -> Response:
    with errors():
        job, data = await Target(owner, pid, bid).media(db, rid)
        profile = job.approval.case.profile
        ext = "png" if profile == "python" else "mp4"
        return Response(data, media_type=MEDIA[profile], headers={"Content-Disposition": f'inline; filename="studio-{rid}.{ext}"', "Content-Security-Policy": "default-src 'none'; sandbox"})


@router.post("/{rid}/keep", status_code=201)
async def render_keep(pid: Id, bid: Id, rid: Id, body: Keep, owner: Owner, db: Database, match: Match = None) -> dict[str, Any]:
    with errors():
        return _ok(await Target(owner, pid, bid).keep(db, rid, body, match))
