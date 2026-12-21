"""Explicit branch-scoped collaboration. No owner-only task, history or original access."""

from importlib.resources import files
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Request, Response

from api.apps.creative_dependencies import CheckoutProof, Database, Interactive, Match, Reader, RequestKey, StudioRoute, Writer, _ok, editor_options, media_form
from api.db.services import studio_assets as assets
from api.db.services import studio_exchange
from api.db.services import studio_store as store
from api.db.services import studio_team as team
from api.db.services.artwork_store import digest
from api.db.services.studio_store import Json
from api.media.studio_collaboration import Admit, Checkout
from api.media.studio_exchange import ReturnCut
from api.media.studio_protocol import Commit, Edit, Id, StudioError

router = APIRouter(prefix="/creative/team", route_class=StudioRoute)
base = "/{project_id}/{branch_id}"


@router.get("/inbox")
async def inbox(db: Database, user: Interactive) -> Json:
    return _ok(await team.inbox(db, user))


@router.get(base)
async def team_status(db: Database, scope: Reader) -> Json:
    return _ok(await team.overview(db, scope))


@router.post(base + "/directory")
async def members(db: Database, scope: Reader, body: Annotated[str, Body(max_length=100, embed=True, alias="search")]) -> Json:
    return _ok(await team.directory(db, scope, body))


@router.post(base + "/members", status_code=201)
async def admit(db: Database, scope: Writer, key: RequestKey, body: Admit) -> Json:
    return _ok(await team.admit(db, scope, key, body))


@router.post(base + "/members/{grant_id}/revoke")
async def remove(db: Database, scope: Writer, grant_id: Id) -> Json:
    return _ok(await team.revoke(db, scope, grant_id))


@router.post(base + "/checkout")
async def checkout(db: Database, scope: Writer, body: Checkout, match: Match = None) -> Json:
    return _ok(await team.checkout(db, scope, body, match))


@router.get(base + "/exchange/blender")
async def blender_adapter(scope: Reader) -> Response:
    # No executable code in the editor ZIP. Download the tool from the
    # authenticated Studio origin, never from a collaborator's return file.
    scope.require()
    return Response(
        files("api.media").joinpath("studio_blender.py").read_bytes(),
        media_type="application/octet-stream",
        headers={"Content-Disposition": 'attachment; filename="cairvo.py"', "Cache-Control": "private, no-store, no-transform"},
    )


@router.post(base + "/exchange")
async def conform_cut(db: Database, scope: Reader, body: ReturnCut, match: Match = None) -> Json:
    return _ok(await studio_exchange.preview(db, scope, body, match))


@router.get(base + "/cut")
async def shared_cut(db: Database, scope: Reader) -> Json:
    data = await team.snapshot(db, scope)
    data["capabilities"] = {**await editor_options(), "planner": False, "shoots": False, "production": False, "collaboration": True}
    return _ok(data)


@router.head(base + "/media/{asset_id}/{variant}", include_in_schema=False)
@router.get(base + "/media/{asset_id}/{variant}")
async def read_proxy(db: Database, scope: Reader, asset_id: Id, variant: Literal["proxy", "poster"], request: Request) -> Response:
    if asset_id not in await team.visible(db, scope):
        raise StudioError("source_missing", 404)
    return await assets.read(db, scope.owner, scope.pid, asset_id, variant, request.headers.get("range"), request.method == "HEAD")


@router.post(base + "/uploads", status_code=201)
async def contribute(db: Database, scope: Reader, user: Interactive, key: RequestKey, request: Request, checkout: CheckoutProof = None) -> Json:
    scope.require("editor")
    if not checkout or not scope.grant_id:
        raise StudioError("checkout_expired", 409)
    await team.enforce(db, scope.owner, scope.bid, scope.uid, checkout)
    access = assets.Contribution(user, scope.bid, scope.grant_id, checkout)
    await db.commit()
    async with media_form(request) as upload:
        row = await assets.upload(db, scope.owner, scope.pid, digest([scope.grant_id, key]), upload, None, contribution=access)
    renewed = await team.access(db, user, scope.pid, scope.bid)
    if renewed.grant_id != scope.grant_id:
        raise StudioError("grant_revoked", 403)
    asset = (await scope.owner.assets(db, scope.pid, {row["id"]}))[row["id"]]
    return _ok(team.proxy_view(asset))


@router.post(base + "/preview")
async def preflight(db: Database, scope: Reader, body: Edit, match: Match = None) -> Json:
    await team.authorize_edit(db, scope, body.document)
    return _ok(await store.preview(db, scope.owner, scope.pid, scope.bid, match, body, branch=scope.branch))


@router.post(base + "/commits", status_code=201)
async def submit(db: Database, scope: Writer, body: Commit, key: RequestKey, match: Match = None, checkout: CheckoutProof = None) -> Json:
    await team.authorize_edit(db, scope, body.document)
    if not scope.grant_id:
        raise StudioError("team_permission", 403)
    result = await store.commit(db, scope.owner, scope.pid, scope.bid, match, digest([scope.grant_id, key]), body, editor=scope.uid, checkout=checkout)
    result.pop("impact", None)
    return _ok(result)
