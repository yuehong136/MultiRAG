"""Project work stays private to the owner. Planning, execution and adoption are independent decisions."""

from typing import Any

from fastapi import APIRouter, BackgroundTasks, Response

from api.apps.creative_dependencies import Database, Match, Owner, RequestKey, StudioRoute, _ok
from api.db.services import studio_assembly, studio_comparison, studio_continuity, studio_director, studio_evidence, studio_mission_worker, studio_missions, studio_schedule
from api.media.studio_continuity import Correction
from api.media.studio_mission import Assembly, BatchRequest, Brief, Control, Draft, PlanRequest, Proof, ReceiptLookup
from api.media.studio_protocol import Id

router = APIRouter(prefix="/creative", route_class=StudioRoute)
MISSIONS = "/projects/{project_id}/missions"


@router.get("/projects/{project_id}/continuity")
async def continuity(project_id: Id, revision_id: Id, owner: Owner, db: Database, match: Match = None) -> dict[str, Any]:
    return _ok(await studio_continuity.index(db, owner, project_id, revision_id, match or ""))


@router.post("/projects/{project_id}/continuity/preview")
async def repair(project_id: Id, body: Correction, owner: Owner, db: Database, match: Match = None) -> dict[str, Any]:
    return _ok(await studio_continuity.preview(db, owner, project_id, match or "", body))


CANDIDATE = "/projects/{project_id}/shoots/{shoot_id}/variants/{variant}"


@router.post(CANDIDATE + "/check")
async def check(project_id: Id, shoot_id: Id, variant: int, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await studio_evidence.recheck(db, owner, project_id, shoot_id, variant))


@router.get(CANDIDATE + "/frame")
async def evidence(project_id: Id, shoot_id: Id, variant: int, at: int, proof: Proof, owner: Owner, db: Database) -> Response:
    return Response(await studio_evidence.frame(db, owner, project_id, shoot_id, variant, at, proof), media_type="image/jpeg")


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


@router.post(MISSIONS + "/receipt")
async def receipt(project_id: Id, body: ReceiptLookup, owner: Owner, db: Database) -> dict[str, Any]:
    """Resolve a lost HTTP response. No submission, lease renewal or execution."""
    return _ok(await studio_missions.receipt(db, owner, project_id, body.branch_id, body.request_id))


@router.get(MISSIONS + "/{mission_id}")
async def detail(project_id: Id, mission_id: Id, owner: Owner, db: Database, branch_id: Id | None = None) -> dict[str, Any]:
    return _ok(await studio_missions.detail(db, owner, project_id, mission_id, branch_id))


@router.get(MISSIONS + "/{mission_id}/comparison")
async def comparison(project_id: Id, mission_id: Id, branch_id: Id, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await studio_comparison.read(db, owner, project_id, mission_id, branch_id))


@router.get(MISSIONS + "/{mission_id}/events")
async def events(project_id: Id, mission_id: Id, branch_id: Id, owner: Owner, db: Database, after: int = 0) -> dict[str, Any]:
    return _ok(await studio_missions.events(db, owner, project_id, mission_id, branch_id, after))


@router.get(MISSIONS + "/{mission_id}/samples/{number}")
async def citation(project_id: Id, mission_id: Id, number: int, proof: Proof, owner: Owner, db: Database) -> Response:
    return Response(await studio_evidence.citation(db, owner, project_id, mission_id, number, proof), media_type="image/jpeg")


@router.post(MISSIONS + "/{mission_id}/preflight", status_code=201)
async def preflight(project_id: Id, mission_id: Id, body: Draft, owner: Owner, db: Database, key: RequestKey, match: Match = None) -> dict[str, Any]:
    return _ok(await studio_schedule.preflight(db, owner, project_id, mission_id, match or "", key, body))


@router.post(MISSIONS + "/{mission_id}/batches", status_code=202)
async def batch(project_id: Id, mission_id: Id, body: BatchRequest, owner: Owner, db: Database, key: RequestKey, tasks: BackgroundTasks, match: Match = None) -> dict[str, Any]:
    value, start = await studio_schedule.reserve(db, owner, project_id, mission_id, match or "", key, body)
    if start:
        tasks.add_task(studio_mission_worker.run, owner, project_id, value["id"], value["epoch"])
    return _ok(value)


@router.post(MISSIONS + "/{mission_id}/control")
async def control(project_id: Id, mission_id: Id, body: Control, owner: Owner, db: Database, key: RequestKey, tasks: BackgroundTasks, match: Match = None) -> dict[str, Any]:
    value, start = await studio_mission_worker.control(db, owner, project_id, mission_id, match or "", key, body)
    if start:
        tasks.add_task(studio_mission_worker.run, owner, project_id, mission_id, value["epoch"])
    return _ok(value)


@router.post(MISSIONS + "/{mission_id}/assembly")
async def assembly(project_id: Id, mission_id: Id, body: Assembly, owner: Owner, db: Database, match: Match = None) -> dict[str, Any]:
    return _ok(await studio_assembly.preview(db, owner, project_id, mission_id, match or "", body))
