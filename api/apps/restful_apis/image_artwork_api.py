"""Personal image studio. All tenancy and owner IDs come from a fresh interactive login."""

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from api.apps.services.artwork_http import ArtworkRoute
from api.db.db_models import ImageEditDraft, ImageLayoutDraft, ImageSeries, get_async_db
from api.db.services import artwork_commands as commands
from api.db.services import artwork_deletion as deletion
from api.db.services import artwork_queries as queries
from api.db.services import artwork_renders as renders
from api.db.services import artwork_suggestions as suggestions
from api.db.services import (
    edit_decisions,
    edit_drafts,
    edit_plans,
    edit_worker,
    layout_background,
    layout_delivery,
    layout_drafts,
    layout_templates,
    project_assets,
    series_delivery,
    series_drafts,
    series_plans,
    series_runs,
    series_worker,
)
from api.db.services.artwork_store import Owner, enabled, version_body
from api.db.services.image_generation_service import run_reserved
from api.db.services.image_usage_service import ImageUsageDenied, image_edit_usage
from api.identity.principal import AuthenticationSource, Principal
from api.media.artwork_pixels import fonts
from api.media.artwork_protocol import MAX_MANIFEST, Compose, Favorite, ImageId, Import, LayerPreview, Patch, Render, RequestId, Search
from api.media.edit_protocol import ApproveEdits, DecideEdits, NewEdits, PlanEdits, SaveEdits
from api.media.layout_protocol import Approve, Background, Decide, Derive, ExportPack, NewDraft, Review, SaveDraft
from api.media.series_protocol import AddAsset, CheckRow, NewSeries, RetryRow, SaveSheet, SeriesPack, StartRun
from api.media.template_protocol import ApplyTemplate, NewTemplate
from api.utils.api_utils import async_current_user

router = APIRouter(prefix="/image-artworks", route_class=ArtworkRoute)


async def _session(user: Principal = Depends(async_current_user)) -> Owner:
    if user.authentication.source is not AuthenticationSource.WEB_SESSION:
        raise HTTPException(status_code=403, detail="interactive_login_required")
    return Owner(user.tenant_id, user.platform_user_id)


async def _reader(owner: Owner = Depends(_session)) -> Owner:
    owner.require()
    return owner


Actor = Annotated[Owner, Depends(_reader)]
Database = Annotated[AsyncSession, Depends(get_async_db)]
Match = Annotated[str | None, Header(alias="If-Match")]
Key = Annotated[RequestId, Header(alias="Idempotency-Key")]


def _ok(data: Any) -> dict[str, Any]:
    return {"code": 0, "message": "success", "data": data}


@router.get("/capabilities")
async def capabilities(owner: Owner = Depends(_session)) -> dict[str, Any]:
    render = enabled(owner.tenant_id, "render")
    faces = await asyncio.to_thread(fonts) if render else {}
    return _ok(
        {
            "schema_versions": [1],
            "enabled": enabled(owner.tenant_id),
            "write": enabled(owner.tenant_id, "write"),
            "compose": render,
            "layouts": enabled(owner.tenant_id, "layouts"),
            "templates": enabled(owner.tenant_id, "templates"),
            "series": enabled(owner.tenant_id, "series"),
            "project_assets": enabled(owner.tenant_id, "project_assets"),
            "background": enabled(owner.tenant_id, "background"),
            "edits": enabled(owner.tenant_id, "edits"),
            "text_suggestions": render and bool(faces),
            "render_formats": ["png"] if render else [],
            "max_manifest_bytes": MAX_MANIFEST,
            "fonts": [{"key": face.key, "family": face.family} for face in faces.values()],
        }
    )


@router.post("/search")
async def search(body: Search, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(await queries.search(db, owner, body))


@router.post("/import")
async def import_saved(body: Import, owner: Actor, db: Database, background: BackgroundTasks) -> dict[str, Any]:
    result = await commands.import_batch(db, owner, body)
    background.add_task(renders.thumbnails, owner, [result["version_id"]])
    return _ok(result)


@router.get("/{artwork_id}")
async def get_work(artwork_id: ImageId, owner: Actor, db: Database, response: Response) -> dict[str, Any]:
    detail = await queries.detail(db, owner, artwork_id)
    response.headers["ETag"] = f'"artwork-{detail["revision"]}"'
    return _ok(detail)


@router.get("/{artwork_id}/versions")
async def versions(
    artwork_id: ImageId, owner: Actor, db: Database, parent_version_id: ImageId | None = None, cursor: str | None = Query(None, max_length=1024), limit: int = Query(20, ge=1, le=50)
) -> dict[str, Any]:
    return _ok(await queries.versions(db, owner, await owner.work(db, artwork_id), parent_version_id, cursor, limit))


@router.get("/{artwork_id}/versions/{version_id}")
async def version(artwork_id: ImageId, version_id: ImageId, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(await version_body(db, owner, await owner.version(db, artwork_id, version_id)))


@router.post("/{artwork_id}/versions", status_code=201)
async def compose(artwork_id: ImageId, body: Compose, owner: Actor, db: Database, background: BackgroundTasks) -> dict[str, Any]:
    result = await commands.compose(db, owner, artwork_id, body)
    background.add_task(renders.thumbnails, owner, [result["version_id"]])
    return _ok(result)


@router.patch("/{artwork_id}")
async def patch(artwork_id: ImageId, body: Patch, owner: Actor, db: Database, response: Response, etag: Match = None) -> dict[str, Any]:
    await commands.patch(db, owner, artwork_id, body, etag)
    return await get_work(artwork_id, owner, db, response)


@router.put("/{artwork_id}/versions/{version_id}/favorite")
async def favorite(artwork_id: ImageId, version_id: ImageId, body: Favorite, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(await commands.favorite(db, owner, artwork_id, version_id, body.favorite))


@router.get("/{artwork_id}/versions/{version_id}/layers/{layer_id}/text-suggestion")
async def text_suggestion(artwork_id: ImageId, version_id: ImageId, layer_id: ImageId, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(await suggestions.read(db, owner, artwork_id, version_id, layer_id))


@router.post("/{artwork_id}/versions/{version_id}/layers/{layer_id}/preview")
async def layer_preview(artwork_id: ImageId, version_id: ImageId, layer_id: ImageId, body: LayerPreview, owner: Actor, db: Database) -> Response:
    data = await renders.layer_preview(db, owner, artwork_id, version_id, layer_id, body)
    return Response(content=data, media_type="image/png", headers={"X-Content-Type-Options": "nosniff"})


@router.post("/{artwork_id}/versions/{version_id}/renders")
async def create_render(artwork_id: ImageId, version_id: ImageId, body: Render, owner: Actor, db: Database, background: BackgroundTasks, response: Response) -> dict[str, Any]:
    row = await renders.queue_render(db, owner, artwork_id, version_id, body.request_id, body.purpose)
    if row.state != "ready":
        response.status_code = 202
        if row.state == "queued":
            background.add_task(renders.process_render, row.id)
    return _ok(renders.info(row))


@router.get("/{artwork_id}/renders/{render_id}")
async def render(artwork_id: ImageId, render_id: ImageId, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(renders.info(await renders.get_render(db, owner, artwork_id, render_id)))


@router.get("/{artwork_id}/deletion-impact")
async def impact(artwork_id: ImageId, owner: Actor, db: Database, version_id: ImageId | None = None) -> dict[str, Any]:
    return _ok(await deletion.impact(db, owner, artwork_id, version_id))


@router.delete("/{artwork_id}")
async def delete_work(artwork_id: ImageId, owner: Actor, db: Database, key: Key, etag: Match = None) -> dict[str, Any]:
    return _ok(await deletion.remove(db, owner, artwork_id, None, key, etag))


@router.delete("/{artwork_id}/versions/{version_id}")
async def delete_version(artwork_id: ImageId, version_id: ImageId, owner: Actor, db: Database, key: Key, etag: Match = None) -> dict[str, Any]:
    return _ok(await deletion.remove(db, owner, artwork_id, version_id, key, etag))


async def _draft(db: Database, owner: Actor, row: ImageLayoutDraft, response: Response) -> dict[str, Any]:
    response.headers["ETag"] = layout_drafts.etag(row)
    return _ok(await layout_drafts.body(db, owner, row))


@router.get("/{artwork_id}/templates")
async def templates(artwork_id: ImageId, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(await layout_templates.list_templates(db, owner, artwork_id))


@router.post("/{artwork_id}/templates", status_code=201)
async def save_template(artwork_id: ImageId, body: NewTemplate, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(await layout_templates.create(db, owner, artwork_id, body))


@router.post("/{artwork_id}/templates/{template_id}/drafts", status_code=201)
async def apply_template(artwork_id: ImageId, template_id: ImageId, body: ApplyTemplate, owner: Actor, db: Database, response: Response) -> dict[str, Any]:
    return await _draft(db, owner, await layout_templates.apply(db, owner, artwork_id, template_id, body), response)


@router.delete("/{artwork_id}/templates/{template_id}")
async def remove_template(artwork_id: ImageId, template_id: ImageId, key: Key, owner: Actor, db: Database) -> dict[str, Any]:
    await layout_templates.remove(db, owner, artwork_id, template_id, key)
    return _ok(True)


@router.get("/{artwork_id}/project-assets")
async def assets(artwork_id: ImageId, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(await project_assets.list_assets(db, owner, artwork_id))


@router.post("/{artwork_id}/project-assets", status_code=201)
async def pin(artwork_id: ImageId, body: AddAsset, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(await project_assets.pin(db, owner, artwork_id, body))


@router.delete("/{artwork_id}/project-assets/{asset_id}")
async def unpin(artwork_id: ImageId, asset_id: ImageId, key: Key, owner: Actor, db: Database) -> dict[str, Any]:
    await project_assets.remove(db, owner, artwork_id, asset_id, key)
    return _ok(True)


async def _sheet(db: Database, owner: Actor, row: ImageSeries, response: Response) -> dict[str, Any]:
    response.headers["ETag"] = series_drafts.etag(row)
    return _ok(await series_drafts.describe(db, owner, row))


@router.get("/{artwork_id}/series")
async def series_list(artwork_id: ImageId, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(await series_drafts.list_sheets(db, owner, artwork_id))


@router.post("/{artwork_id}/series", status_code=201)
async def new_sheet(artwork_id: ImageId, body: NewSeries, owner: Actor, db: Database, response: Response) -> dict[str, Any]:
    return await _sheet(db, owner, await series_drafts.create(db, owner, artwork_id, body), response)


@router.get("/{artwork_id}/series/{series_id}")
async def read_sheet(artwork_id: ImageId, series_id: ImageId, owner: Actor, db: Database, response: Response) -> dict[str, Any]:
    return await _sheet(db, owner, await series_drafts.get(db, owner, artwork_id, series_id), response)


@router.patch("/{artwork_id}/series/{series_id}")
async def save_sheet(artwork_id: ImageId, series_id: ImageId, body: SaveSheet, owner: Actor, db: Database, response: Response, etag: Match = None) -> dict[str, Any]:
    return await _sheet(db, owner, await series_drafts.save(db, owner, artwork_id, series_id, body.sheet, etag), response)


@router.delete("/{artwork_id}/series/{series_id}")
async def remove_sheet(artwork_id: ImageId, series_id: ImageId, key: Key, owner: Actor, db: Database, etag: Match = None) -> dict[str, Any]:
    await series_drafts.remove(db, owner, artwork_id, series_id, etag, key)
    return _ok(True)


@router.post("/{artwork_id}/series/{series_id}/plans")
async def proof_series(artwork_id: ImageId, series_id: ImageId, body: CheckRow, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(await series_plans.plan(db, owner, artwork_id, series_id, body))


@router.post("/{artwork_id}/series/{series_id}/runs", status_code=202)
async def start_series(artwork_id: ImageId, series_id: ImageId, body: StartRun, owner: Actor, db: Database, background: BackgroundTasks) -> dict[str, Any]:
    run_id = await series_runs.start(db, owner, artwork_id, series_id, body)
    result = await series_runs.status(db, owner, artwork_id, series_id, run_id)
    if result["state"] in series_drafts.ACTIVE:
        background.add_task(series_worker.dispatch, owner, run_id)
    return _ok(result)


@router.get("/{artwork_id}/series/{series_id}/runs/{run_id}")
async def series_status(artwork_id: ImageId, series_id: ImageId, run_id: ImageId, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(await series_runs.status(db, owner, artwork_id, series_id, run_id))


@router.post("/{artwork_id}/series/{series_id}/runs/{run_id}/retry", status_code=202)
async def retry_series(artwork_id: ImageId, series_id: ImageId, run_id: ImageId, body: RetryRow, owner: Actor, db: Database, background: BackgroundTasks) -> dict[str, Any]:
    await series_runs.retry(db, owner, artwork_id, series_id, run_id, body)
    result = await series_runs.status(db, owner, artwork_id, series_id, run_id)
    if result["state"] in series_drafts.ACTIVE:
        background.add_task(series_worker.dispatch, owner, run_id)
    return _ok(result)


@router.post("/{artwork_id}/series/{series_id}/runs/{run_id}/export-packs")
async def series_pack(artwork_id: ImageId, series_id: ImageId, run_id: ImageId, body: SeriesPack, owner: Actor, db: Database) -> Response:
    content = await series_delivery.pack(db, owner, artwork_id, series_id, run_id, body)
    return Response(
        content=content,
        media_type="image/png" if body.format == "png" else "application/zip",
        headers={"X-Content-Type-Options": "nosniff", "Content-Disposition": f'attachment; filename="series.{body.format}"'},
    )


@router.get("/{artwork_id}/drafts")
async def drafts(artwork_id: ImageId, base_version_id: ImageId, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(await layout_drafts.list_drafts(db, owner, artwork_id, base_version_id))


@router.post("/{artwork_id}/drafts", status_code=201)
async def new_draft(artwork_id: ImageId, body: NewDraft, owner: Actor, db: Database, response: Response) -> dict[str, Any]:
    return await _draft(db, owner, await layout_drafts.create(db, owner, artwork_id, body), response)


@router.get("/{artwork_id}/drafts/{draft_id}")
async def read_draft(artwork_id: ImageId, draft_id: ImageId, owner: Actor, db: Database, response: Response) -> dict[str, Any]:
    return await _draft(db, owner, await layout_drafts.get(db, owner, artwork_id, draft_id), response)


@router.patch("/{artwork_id}/drafts/{draft_id}")
async def save_draft(artwork_id: ImageId, draft_id: ImageId, body: SaveDraft, owner: Actor, db: Database, response: Response, etag: Match = None) -> dict[str, Any]:
    return await _draft(db, owner, await layout_drafts.save(db, owner, artwork_id, draft_id, body, etag), response)


@router.delete("/{artwork_id}/drafts/{draft_id}")
async def remove_draft(artwork_id: ImageId, draft_id: ImageId, owner: Actor, db: Database, etag: Match = None) -> dict[str, Any]:
    await layout_drafts.remove(db, owner, artwork_id, draft_id, etag)
    return _ok(True)


@router.post("/{artwork_id}/drafts/{draft_id}/plans")
async def proof(artwork_id: ImageId, draft_id: ImageId, body: Review, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(await layout_delivery.plan(db, owner, artwork_id, draft_id, body))


@router.post("/{artwork_id}/drafts/{draft_id}/background-plans")
async def plan_background(artwork_id: ImageId, draft_id: ImageId, body: Background, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(await layout_background.plan(db, owner, artwork_id, draft_id, body))


@router.post("/{artwork_id}/drafts/{draft_id}/background-runs", status_code=202)
async def run_background(artwork_id: ImageId, draft_id: ImageId, body: Approve, owner: Actor, db: Database, background: BackgroundTasks) -> dict[str, Any]:
    batch, created = await layout_background.approve(db, owner, artwork_id, draft_id, body)
    if created:
        background.add_task(run_reserved, batch.id)
    return _ok({"batch_id": batch.id})


@router.post("/{artwork_id}/drafts/{draft_id}/candidate")
async def decide_background(artwork_id: ImageId, draft_id: ImageId, body: Decide, owner: Actor, db: Database, response: Response, etag: Match = None) -> dict[str, Any]:
    return await _draft(db, owner, await layout_drafts.decide(db, owner, artwork_id, draft_id, body, etag), response)


@router.post("/{artwork_id}/derivations", status_code=201)
async def derive(artwork_id: ImageId, body: Derive, owner: Actor, db: Database, background: BackgroundTasks) -> dict[str, Any]:
    result = await layout_delivery.derive(db, owner, artwork_id, body)
    background.add_task(renders.thumbnails, owner, result["version_ids"])
    return _ok(result)


@router.post("/{artwork_id}/export-packs")
async def export_pack(artwork_id: ImageId, body: ExportPack, owner: Actor, db: Database) -> Response:
    archive = await layout_delivery.pack(db, owner, artwork_id, body)
    return Response(content=archive, media_type="application/zip", headers={"X-Content-Type-Options": "nosniff", "Content-Disposition": 'attachment; filename="artwork.zip"'})


async def _edits(db: Database, owner: Actor, row: ImageEditDraft, response: Response) -> dict[str, Any]:
    response.headers["ETag"] = edit_drafts.etag(row)
    return _ok(await edit_drafts.body(db, owner, row))


@router.get("/{artwork_id}/edits")
async def edit_sessions(artwork_id: ImageId, base_version_id: ImageId, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(await edit_drafts.list_drafts(db, owner, artwork_id, base_version_id))


@router.post("/{artwork_id}/edits", status_code=201)
async def new_edits(artwork_id: ImageId, body: NewEdits, owner: Actor, db: Database, response: Response) -> dict[str, Any]:
    return await _edits(db, owner, await edit_drafts.create(db, owner, artwork_id, body), response)


@router.get("/{artwork_id}/edits/{draft_id}")
async def read_edits(artwork_id: ImageId, draft_id: ImageId, owner: Actor, db: Database, response: Response) -> dict[str, Any]:
    return await _edits(db, owner, await edit_drafts.get(db, owner, artwork_id, draft_id), response)


@router.get("/{artwork_id}/edits/{draft_id}/usage")
async def edit_usage(artwork_id: ImageId, draft_id: ImageId, owner: Actor, db: Database) -> dict[str, Any]:
    row = await edit_drafts.get(db, owner, artwork_id, draft_id)
    try:
        return _ok(await image_edit_usage(db, row))
    except ImageUsageDenied:
        raise HTTPException(status_code=403, detail="image_usage_denied") from None


@router.patch("/{artwork_id}/edits/{draft_id}")
async def update_edits(artwork_id: ImageId, draft_id: ImageId, body: SaveEdits, owner: Actor, db: Database, response: Response, etag: Match = None) -> dict[str, Any]:
    return await _edits(db, owner, await edit_drafts.save(db, owner, artwork_id, draft_id, body, etag), response)


@router.delete("/{artwork_id}/edits/{draft_id}")
async def remove_edits(artwork_id: ImageId, draft_id: ImageId, owner: Actor, db: Database, etag: Match = None) -> dict[str, Any]:
    await edit_drafts.remove(db, owner, artwork_id, draft_id, etag)
    return _ok(True)


@router.post("/{artwork_id}/edits/{draft_id}/plans")
async def plan_edits(artwork_id: ImageId, draft_id: ImageId, body: PlanEdits, owner: Actor, db: Database) -> dict[str, Any]:
    return _ok(await edit_plans.plan(db, owner, artwork_id, draft_id, body))


@router.post("/{artwork_id}/edits/{draft_id}/runs", status_code=202)
async def run_edits(artwork_id: ImageId, draft_id: ImageId, body: ApproveEdits, owner: Actor, db: Database, background: BackgroundTasks) -> dict[str, Any]:
    run, created = await edit_plans.approve(db, owner, artwork_id, draft_id, body)
    if created:
        background.add_task(edit_worker.dispatch, owner, run["run_id"])
    return _ok(run)


@router.post("/{artwork_id}/edits/{draft_id}/decisions")
async def decide_edits(artwork_id: ImageId, draft_id: ImageId, body: DecideEdits, owner: Actor, db: Database, background: BackgroundTasks) -> dict[str, Any]:
    result = await edit_decisions.decide(db, owner, artwork_id, draft_id, body)
    if result["version_ids"]:
        background.add_task(renders.thumbnails, owner, result["version_ids"])
    return _ok(result)
