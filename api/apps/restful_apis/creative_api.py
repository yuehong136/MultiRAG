"""Cairvo Studio. Private inputs are never echoed by validation errors."""

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response

from api.apps.creative_dependencies import CheckoutProof, Database, Interactive, Match, Owner, RequestKey, StudioRoute, _ok, _user, editor_options, layer_form, media_form
from api.db.services import studio_adapters, studio_dailies, studio_inputs, studio_missions, studio_render, studio_runner, studio_runs, studio_scene_worker, studio_shoots, studio_skills, studio_team
from api.db.services import studio_assets as assets
from api.db.services import studio_bakes as bakes
from api.db.services import studio_jobs as jobs
from api.db.services import studio_performance as performance
from api.db.services import studio_planner as planner
from api.db.services import studio_scene_packages as scenes
from api.db.services import studio_store as store
from api.db.services import studio_takes as pairs
from api.media import studio_board_files as board_files
from api.media import studio_character as character
from api.media import studio_moves as moves
from api.media.studio_batch import Control, Mode, Selection, Start
from api.media.studio_direction import MAX_ALTERNATIVES, MAX_SECONDS, Approval, Direction
from api.media.studio_frame_layers import Language
from api.media.studio_protocol import FPS, Bake, Commit, Create, Edit, Export, Fork, Format, Freeze, Id, ImportSource, Plan, SceneTitle, Windward
from api.media.studio_takes import Ask, Choice, Takes
from api.skills.usage import Hash, Pin

router = APIRouter(prefix="/creative", route_class=StudioRoute)


@router.get("/capabilities")
async def capabilities(actor: store.Actor = Depends(_user)) -> dict[str, Any]:
    shared_inbox = bool(studio_team.shared_tenants())
    if not actor.allowed():
        return _ok({"enabled": False, "shared_inbox": shared_inbox})
    return _ok(
        {
            **await editor_options(),
            "planner": actor.allowed(True),
            "shoots": True,
            "board_exports": list(board_files.MIME),
            "production": studio_dailies.enabled(actor),
            "blender": performance.enabled(actor),
            "skills": studio_skills.enabled(actor),
            "skill_render": studio_render.enabled(actor),
            "director": studio_missions.enabled(actor),
            "sequence": studio_missions.sequence_enabled(actor),
            "collaboration": studio_team.enabled(actor),
            "shared_inbox": shared_inbox,
            "windward": await asyncio.to_thread(assets.windward_available),
            "lan": await asyncio.to_thread(character.available),
        }
    )


@router.post("/skill-renders/availability")
async def render_availability(body: Pin, actor: Interactive, db: Database) -> dict[str, Any]:
    return _ok(await studio_render.availability(db, actor, body))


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


@router.get("/projects/{project_id}/revisions/{revision_id}/board-poster")
async def board_poster(project_id: Id, revision_id: Id, owner: Owner, db: Database) -> Response:
    return await assets.board_poster(db, owner, project_id, revision_id)


@router.get("/projects/{project_id}/revisions/{revision_id}/board.{kind}")
async def layered_board(project_id: Id, revision_id: Id, kind: board_files.Kind, owner: Owner, db: Database, include_hidden: Literal["yes", "no"] = "no") -> Response:
    return await assets.layered_board(db, owner, project_id, revision_id, kind=kind, hidden=include_hidden == "yes")


@router.post("/projects/{project_id}/branches/{branch_id}/preview")
async def preview(project_id: Id, branch_id: Id, body: Edit, owner: Owner, db: Database, match: Match = None) -> dict[str, Any]:
    return _ok(await store.preview(db, owner, project_id, branch_id, match, body))


@router.post("/projects/{project_id}/branches/{branch_id}/commits", status_code=201)
async def apply_change(
    project_id: Id, branch_id: Id, body: Commit, key: RequestKey, response: Response, owner: Owner, db: Database, match: Match = None, checkout: CheckoutProof = None
) -> dict[str, Any]:
    data = await store.commit(db, owner, project_id, branch_id, match, key, body, checkout=checkout)
    response.headers["ETag"] = '"' + data["id"] + '"'
    return _ok(data)


@router.get("/projects/{project_id}/assets/{asset_id}/uses")
async def locate(project_id: Id, asset_id: Id, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await store.locate(db, owner, project_id, asset_id))


@router.post("/projects/{project_id}/uploads", status_code=201)
async def upload(project_id: Id, key: RequestKey, request: Request, owner: Owner, db: Database, replace: Id | None = None) -> dict[str, Any]:
    async with media_form(request) as file:
        return _ok(await assets.upload(db, owner, project_id, key, file, replace))


@router.get("/samples/lan/{pose}/poster")
async def character_poster(pose: character.Pose, owner: Owner) -> Response:
    return Response(await asyncio.to_thread(character.poster, pose), media_type="image/webp")


@router.post("/projects/{project_id}/stage-frames/uploads", status_code=201)
async def upload_stage_frame(project_id: Id, key: RequestKey, request: Request, owner: Owner, db: Database, gate: Format, frame: int, language: Language) -> dict[str, Any]:
    async with layer_form(request, gate, frame, language) as batch:
        return _ok(await assets.frame_layers(db, owner, project_id, key, batch))


@router.get("/projects/{project_id}/samples/lan/{version}/model")
async def sample_actor(project_id: Id, version: int, owner: Owner, db: Database) -> Response:
    await owner.project(db, project_id)
    await db.commit()
    return Response(await asyncio.to_thread(character.sample_rig, version), media_type="model/gltf-binary")


@router.post("/projects/{project_id}/samples/lan", status_code=201)
async def character_copy(project_id: Id, key: RequestKey, body: character.Character, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await assets.practice_character(db, owner, project_id, key, body))


@router.post("/projects/{project_id}/samples/windward", status_code=201)
async def practice(project_id: Id, key: RequestKey, body: Windward, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await assets.practice(db, owner, project_id, key, body))


@router.post("/projects/{project_id}/copies", status_code=201)
async def attach(project_id: Id, key: RequestKey, body: ImportSource, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await assets.attach(db, owner, project_id, key, body))


@router.post("/projects/{project_id}/boards", status_code=201)
async def freeze(project_id: Id, key: RequestKey, body: Freeze, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await assets.freeze(db, owner, project_id, key, body))


@router.head("/projects/{project_id}/assets/{asset_id}/content/{variant}", include_in_schema=False)
@router.get("/projects/{project_id}/assets/{asset_id}/content/{variant}")
async def asset_content(project_id: Id, asset_id: Id, variant: Literal["original", "proxy", "poster"], request: Request, owner: Owner, db: Database) -> Response:
    return await assets.read(db, owner, project_id, asset_id, variant, request.headers.get("range"), request.method == "HEAD")


@router.get("/planners")
async def planners(owner: Owner, db: Database) -> dict[str, Any]:
    owner.require(True)
    return _ok({"items": await planner.choices(db, owner.tenant_id), "max_output": planner.MAX_OUTPUT})


@router.post("/projects/{project_id}/plans", status_code=202)
async def propose(project_id: Id, body: Plan, key: RequestKey, owner: Owner, db: Database, tasks: BackgroundTasks) -> dict[str, Any]:
    item, start = await jobs.reserve(db, owner, project_id, key, body)
    if start:
        tasks.add_task(jobs.run, owner, project_id, item["id"], body)
    return _ok(item)


@router.post("/projects/{project_id}/takes", status_code=202)
async def two_takes(project_id: Id, body: Takes | Ask, key: RequestKey, owner: Owner, db: Database, tasks: BackgroundTasks) -> dict[str, Any]:
    """Two takes of one shot on the same footsteps. Given in full they cost nothing. Asked for in one sentence they cost one call."""
    items, start = await pairs.reserve(db, owner, project_id, key, body)
    if start:
        if isinstance(body, Ask):
            tasks.add_task(jobs.run, owner, project_id, items[0]["id"], body)
        for item in items:
            tasks.add_task(jobs.run, owner, project_id, item["id"])
    return _ok({"items": items})


@router.post("/projects/{project_id}/takes/{group_id}/choice")
async def choose_take(project_id: Id, group_id: Id, body: Choice, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok({"items": await pairs.choose(db, owner, project_id, group_id, body)})


@router.get("/projects/{project_id}/performance")
async def performance_options(project_id: Id, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await performance.options(db, owner, project_id))


@router.post("/projects/{project_id}/performance/preview")
async def preview_movement(project_id: Id, body: moves.Preview, owner: Owner, db: Database) -> dict[str, Any]:
    """Private, deterministic preview. The source may include unsaved edits. No render, storage or model access."""
    await owner.project(db, project_id)
    return _ok(moves.preview(body))


@router.post("/projects/{project_id}/performance/retarget")
async def retarget_movement(project_id: Id, body: moves.Mapping, owner: Owner, db: Database) -> dict[str, Any]:
    """Transient semantic joints only, never the source BVH, paths or remote references."""
    await owner.project(db, project_id)
    return _ok(moves.retarget(body))


@router.get("/projects/{project_id}/performance/rigs/{sha256}")
async def performance_model(project_id: Id, sha256: Hash, owner: Owner, db: Database) -> Response:
    return Response(await performance.model(db, owner, project_id, sha256), media_type="model/gltf-binary", headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.post("/projects/{project_id}/performances", status_code=202)
async def perform(project_id: Id, body: Bake, key: RequestKey, owner: Owner, db: Database, tasks: BackgroundTasks) -> dict[str, Any]:
    item, start = await jobs.reserve(db, owner, project_id, key, body)
    if start:
        tasks.add_task(jobs.run, owner, project_id, item["id"])
    return _ok(item)


@router.head("/projects/{project_id}/jobs/{job_id}/movie", include_in_schema=False)
@router.get("/projects/{project_id}/jobs/{job_id}/movie")
async def performance_movie(project_id: Id, job_id: Id, owner: Owner, db: Database, request: Request) -> Response:
    return await bakes.preview(db, owner, project_id, job_id, request.headers.get("range"), request.method == "HEAD")


@router.post("/projects/{project_id}/jobs/{job_id}/keep", status_code=201)
async def performance_keep(project_id: Id, job_id: Id, body: bakes.Keep, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await bakes.keep(db, owner, project_id, job_id, body))


@router.post("/projects/{project_id}/revisions/{revision_id}/title-preview")
async def title_preview(project_id: Id, revision_id: Id, body: SceneTitle, owner: Owner, db: Database) -> Response:
    image = await scenes.title_proof(db, owner, project_id, revision_id, body)
    return Response(image, media_type="image/png", headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.post("/projects/{project_id}/exports", status_code=202)
async def export(project_id: Id, body: Export, key: RequestKey, owner: Owner, db: Database, tasks: BackgroundTasks) -> dict[str, Any]:
    item, start = await jobs.reserve(db, owner, project_id, key, body)
    if start:
        tasks.add_task(jobs.run, owner, project_id, item["id"])
    return _ok(item)


@router.get("/projects/{project_id}/jobs")
async def receipts(project_id: Id, owner: Owner, db: Database, branch_id: Id | None = None) -> dict[str, Any]:
    return _ok(await jobs.recent(db, owner, project_id, branch_id))


@router.get("/projects/{project_id}/jobs/{job_id}")
async def status(project_id: Id, job_id: Id, owner: Owner, db: Database) -> dict[str, Any]:
    job = await jobs.find(db, owner, project_id, job_id)
    if "scenes" in job.payload:
        await studio_team.check_owner(db, owner)
    return _ok(jobs.view(job, detail=True))


@router.post("/projects/{project_id}/jobs/{job_id}/cancel")
async def cancel(project_id: Id, job_id: Id, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await jobs.cancel(db, owner, project_id, job_id))


@router.post("/projects/{project_id}/jobs/{job_id}/resume", status_code=202)
async def resume(project_id: Id, job_id: Id, owner: Owner, db: Database, tasks: BackgroundTasks) -> dict[str, Any]:
    item, start = await jobs.resume(db, owner, project_id, job_id)
    if start:
        tasks.add_task(jobs.run, owner, project_id, item["id"])
    return _ok(item)


@router.head("/projects/{project_id}/jobs/{job_id}/content", include_in_schema=False)
@router.get("/projects/{project_id}/jobs/{job_id}/content")
async def delivery(project_id: Id, job_id: Id, owner: Owner, db: Database, request: Request) -> Response:
    return await jobs.content(db, owner, project_id, job_id, request.headers.get("range"), request.method == "HEAD")


@router.get("/shoots")
async def shoot_catalog(owner: Owner, db: Database) -> dict[str, Any]:
    return _ok({"items": await studio_adapters.catalog(db, owner), "max_variants": MAX_ALTERNATIVES, "max_frames": MAX_SECONDS * FPS})


@router.get("/projects/{project_id}/revisions/{revision_id}/frames/{target_id}")
async def source_frame(project_id: Id, revision_id: Id, target_id: Id, frame: int, owner: Owner, db: Database) -> Response:
    return Response(await studio_inputs.extract(db, owner, project_id, revision_id, target_id, frame), media_type="image/png")


@router.get("/projects/{project_id}/shoots")
async def shoots(project_id: Id, branch_id: Id, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await studio_shoots.recent(db, owner, project_id, branch_id))


@router.get("/projects/{project_id}/shoots/{shoot_id}")
async def shoot_status(project_id: Id, shoot_id: Id, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(studio_shoots.view(await studio_shoots.find(db, owner, project_id, shoot_id)))


@router.post("/projects/{project_id}/shoots", status_code=201)
async def shoot_quote(project_id: Id, body: Direction, key: RequestKey, owner: Owner, db: Database, match: Match = None) -> dict[str, Any]:
    return _ok(await studio_shoots.quote(db, owner, project_id, match or "", key, body))


@router.post("/projects/{project_id}/shoots/{shoot_id}/approve", status_code=202)
async def shoot_approve(project_id: Id, shoot_id: Id, body: Approval, key: RequestKey, owner: Owner, db: Database, tasks: BackgroundTasks, match: Match = None) -> dict[str, Any]:
    item, start = await studio_shoots.approve(db, owner, project_id, shoot_id, match or "", key, body)
    if start:
        tasks.add_task(studio_runner.run, owner, project_id, shoot_id, body.direction)
    return _ok(item)


@router.post("/projects/{project_id}/shoots/{shoot_id}/stop")
async def shoot_stop(project_id: Id, shoot_id: Id, owner: Owner, db: Database) -> dict[str, Any]:
    return _ok(await studio_shoots.stop(db, owner, project_id, shoot_id))


@router.post("/projects/{project_id}/shoots/{shoot_id}/collect", status_code=202)
async def shoot_collect(project_id: Id, shoot_id: Id, owner: Owner, db: Database, tasks: BackgroundTasks) -> dict[str, Any]:
    item, start = await studio_shoots.collect(db, owner, project_id, shoot_id)
    if start:
        tasks.add_task(studio_runner.run, owner, project_id, shoot_id)
    return _ok(item)


@router.get("/scene-models")
async def scene_models(owner: Owner, db: Database) -> dict[str, Any]:
    return _ok({"items": await studio_dailies.choices(db, owner)})


@router.get("/projects/{project_id}/scene-runs")
async def scene_runs(project_id: Id, branch_id: Id, owner: Owner, db: Database, run_id: Id | None = None) -> dict[str, Any]:
    return _ok(await studio_runs.recent(db, owner, project_id, branch_id, run_id))


@router.get("/projects/{project_id}/scene-runs/history")
async def scene_history(
    project_id: Id,
    branch_id: Id,
    owner: Owner,
    db: Database,
    before: Id | None = None,
    mode: Mode | None = None,
    revision_id: Id | None = None,
    attention: bool = False,
) -> dict[str, Any]:
    return _ok(await studio_runs.history(db, owner, project_id, branch_id, before, mode, revision_id, attention))


@router.post("/projects/{project_id}/scene-runs/quote")
async def scene_quote(project_id: Id, body: Selection, key: RequestKey, owner: Owner, db: Database, match: Match = None) -> dict[str, Any]:
    return _ok(await studio_runs.quote(db, owner, project_id, body, key, match))


@router.post("/projects/{project_id}/scene-runs", status_code=202)
async def start_scenes(project_id: Id, body: Start, key: RequestKey, owner: Owner, db: Database, tasks: BackgroundTasks, match: Match = None) -> dict[str, Any]:
    item, lease = await studio_runs.start(db, owner, project_id, body, key, match)
    if lease:
        tasks.add_task(studio_scene_worker.run, owner, project_id, item["id"], lease)
    return _ok(item)


@router.post("/projects/{project_id}/scene-runs/{run_id}/control")
async def control_scenes(project_id: Id, run_id: Id, body: Control, key: RequestKey, owner: Owner, db: Database, tasks: BackgroundTasks, match: Match = None) -> dict[str, Any]:
    item, lease = await studio_runs.control(db, owner, project_id, run_id, body, key, match)
    if lease:
        tasks.add_task(studio_scene_worker.run, owner, project_id, item["id"], lease)
    return _ok(item)


@router.head("/projects/{project_id}/scene-runs/{run_id}/content/{target_id}", include_in_schema=False)
@router.get("/projects/{project_id}/scene-runs/{run_id}/content/{target_id}")
async def scene_content(project_id: Id, run_id: Id, target_id: Id, request: Request, owner: Owner, db: Database) -> Response:
    return await studio_runs.content(db, owner, project_id, run_id, target_id, request.headers.get("range"), request.method == "HEAD")
