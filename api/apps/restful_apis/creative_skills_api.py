"""Versioned methods for the Studio workspace. Only a web owner can submit a trial."""

from hashlib import sha256
from importlib.resources import files
from typing import Annotated, Any

from fastapi import APIRouter, Query, Response

from api.apps.creative_dependencies import Database, Match, Owner, RequestKey, StudioRoute, _ok
from api.db.services import studio_experience, studio_inputs, studio_shoots, studio_skills
from api.media.studio_experience import Capture, Language
from api.media.studio_protocol import Id, StudioError
from api.media.studio_recipe import Edition, Rehearse, ToolCheck
from api.skills.usage import Hash

router = APIRouter(prefix="/creative", route_class=StudioRoute)


@router.get("/skills")
async def skills(owner: Owner, db: Database, before: Id | None = None) -> dict[str, Any]:
    return _ok(await studio_skills.shelf(db, owner, before))


@router.get("/skills/cli")
async def cli(owner: Owner) -> Response:
    studio_skills.require(owner)
    return Response(
        files("api.media").joinpath("studio_skill_cli.py").read_bytes(),
        media_type="application/octet-stream",
        headers={"Content-Disposition": 'attachment; filename="cairvo_skill.py"', "Cache-Control": "private, no-store, no-transform"},
    )


@router.post("/skills", status_code=201)
async def add(body: Edition, owner: Owner, db: Database, key: RequestKey) -> dict[str, Any]:
    return _ok(await studio_skills.write(db, owner, key, body))


@router.get("/skills/{series_id}/editions")
async def history(series_id: Id, owner: Owner, db: Database, before: Annotated[int, Query(gt=0)] | None = None) -> dict[str, Any]:
    return _ok(await studio_skills.editions(db, owner, series_id, before))


@router.get("/skills/{series_id}/editions/{edition_id}")
async def source(series_id: Id, edition_id: Id, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await studio_skills.source(db, owner, series_id, edition_id))


@router.post("/skills/{series_id}/editions", status_code=201)
async def change(series_id: Id, body: Edition, owner: Owner, db: Database, key: RequestKey, match: Match = None) -> dict[str, Any]:
    return _ok(await studio_skills.write(db, owner, key, body, series_id, match))


@router.post("/skills/{series_id}/retire", status_code=201)
async def retire(series_id: Id, owner: Owner, db: Database, key: RequestKey, match: Match = None) -> dict[str, Any]:
    return _ok(await studio_skills.write(db, owner, key, None, series_id, match))


@router.post("/projects/{project_id}/skill-check")
async def check(project_id: Id, body: ToolCheck, owner: Owner, db: Database, match: Match = None) -> dict[str, Any]:
    return _ok(await studio_inputs.check_tool(db, owner, project_id, body, match or ""))


@router.post("/projects/{project_id}/skill-quotes", status_code=201)
async def rehearse(project_id: Id, body: Rehearse, owner: Owner, db: Database, key: RequestKey, match: Match = None) -> dict[str, Any]:
    spec = await studio_skills.direction(db, owner, body)
    offer = await studio_shoots.quote(db, owner, project_id, match or "", key, spec)
    # Only this no-store response carries the full text, so the user sees the exact one-time request before approval.
    return _ok({"offer": offer, "direction": spec.model_dump()})


@router.post("/projects/{project_id}/skills/capture")
async def capture(project_id: Id, body: Capture, owner: Owner, db: Database, match: Match = None) -> dict[str, Any]:
    return _ok(await studio_experience.capture(db, owner, project_id, body, match))


@router.post("/projects/{project_id}/skills/compare")
async def compare(project_id: Id, body: Rehearse, owner: Owner, db: Database, match: Match = None) -> dict[str, Any]:
    return _ok(await studio_experience.compare(db, owner, project_id, body, match))


@router.get("/skills/{series_id}/editions/{edition_id}/kit")
async def guide(series_id: Id, edition_id: Id, language: Language, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await studio_experience.guide(db, owner, series_id, edition_id, language))


@router.get("/skills/{series_id}/editions/{edition_id}/kit.zip")
async def kit(series_id: Id, edition_id: Id, language: Language, expected: Hash, owner: Owner, db: Database) -> Response:
    _, package = await studio_experience.kit(db, owner, series_id, edition_id, language)
    data = package.bundle()
    if sha256(data).hexdigest() != expected:
        raise StudioError("skill_changed", 409)
    return Response(data, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{package.name}.zip"', "Cache-Control": "private, no-store, no-transform"})
