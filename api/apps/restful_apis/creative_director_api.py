"""Project work stays private to the owner. Planning, execution and adoption are independent decisions."""

from typing import Any

from fastapi import APIRouter, BackgroundTasks

from api.apps.creative_dependencies import Database, Match, Owner, RequestKey, StudioRoute, _ok
from api.db.services import studio_director, studio_missions
from api.media.studio_mission import Brief, PlanRequest
from api.media.studio_protocol import Id

router = APIRouter(prefix="/creative", route_class=StudioRoute)
MISSIONS = "/projects/{project_id}/missions"


@router.get("/director-models")
async def models(owner: Owner, db: Database) -> dict[str, Any]:
    return _ok({"items": await studio_director.models(db, owner)})


@router.post(MISSIONS + "/quote")
async def quote(project_id: Id, body: Brief, owner: Owner, db: Database, match: Match = None) -> dict[str, Any]:
    return _ok(await studio_director.quote(db, owner, project_id, body, match or ""))


@router.post(MISSIONS, status_code=202)
async def plan(project_id: Id, body: PlanRequest, owner: Owner, db: Database, key: RequestKey, tasks: BackgroundTasks, match: Match = None) -> dict[str, Any]:
    value, images = await studio_director.start(db, owner, project_id, match or "", key, body)
    if images is not None:
        tasks.add_task(studio_director.run, owner, project_id, value["id"], body, images)
    return _ok(value)


@router.get(MISSIONS)
async def history(project_id: Id, branch_id: Id, owner: Owner, db: Database, before: Id | None = None) -> dict[str, Any]:
    return _ok(await studio_missions.history(db, owner, project_id, branch_id, before))


@router.get(MISSIONS + "/{mission_id}")
async def detail(project_id: Id, mission_id: Id, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await studio_missions.detail(db, owner, project_id, mission_id))
