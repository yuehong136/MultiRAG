"""Optional, session-only import flow on the immutable Python asset protocol."""

import asyncio
import threading

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile

from api.apps.restful_apis.skill_api import Key, Service, bounded_read, success
from api.apps.restful_apis.skill_use_api import Interactive, UseRoute
from api.skills import imports
from api.skills.import_review import Review
from api.skills.import_sources import ImportSpec, Snapshot
from api.skills.package import MAX_FILE_SIZE, MAX_FILES, MAX_TOTAL_SIZE
from api.skills.schemas import SkillError, idempotency_key
from api.skills.usage import Identity


class ImportRoute(UseRoute):
    protocol_header = True


router = APIRouter(prefix="/skill-assets/spaces/{space_id}", route_class=ImportRoute)
_SLOTS = threading.BoundedSemaphore(3)


def _inspect(spec: ImportSpec, uploads: list[bytes]) -> tuple[Snapshot, Review | None]:
    if not _SLOTS.acquire(blocking=False):
        raise SkillError(429, "IMPORT_BUSY", "Please try again after another inspection finishes")
    try:
        return imports.resolve(spec, uploads)
    finally:
        _SLOTS.release()


async def _input(request: Request, tenant: str, space_id: str, svc: Service, *, install: bool) -> tuple[ImportSpec, Snapshot, Review | None]:
    imports.require(tenant)
    await svc.space(tenant, space_id)
    await svc.db.rollback()
    # The locator is JSON in a form field, never a server path, query string or command.
    async with request.form(max_files=MAX_FILES, max_fields=1, max_part_size=2 * 1024 * 1024) as form:
        raw = form.get("source")
        if not isinstance(raw, str) or any(k not in {"source", "file"} for k in form):
            raise SkillError(422, "INVALID_IMPORT_SOURCE", "Expected one source and optional file parts")
        spec = ImportSpec.model_validate_json(raw)
        if install and (not spec.root or not spec.expected or (spec.kind == "github" and not spec.revision) or (spec.kind == "clawhub" and not spec.release)):
            raise SkillError(422, "IMPORT_PREVIEW_REQUIRED", "Confirm a specific preview and snapshot first")
        if not install and spec.expected:
            raise SkillError(422, "INVALID_IMPORT_SOURCE", "A preview does not take approval")
        uploads: list[bytes] = []
        total = 0
        for f in form.getlist("file"):
            if not isinstance(f, UploadFile) or spec.kind in {"github", "clawhub"}:
                raise SkillError(422, "INVALID_IMPORT_SOURCE", "Unexpected upload")
            part = await bounded_read(f, MAX_TOTAL_SIZE if spec.kind == "zip" else MAX_FILE_SIZE)
            total += len(part)
            if total > MAX_TOTAL_SIZE:
                raise SkillError(413, "PACKAGE_TOO_LARGE", "Upload exceeds total byte limit")
            uploads.append(part)
    source, review = await asyncio.to_thread(_inspect, spec, uploads)
    imports.require(tenant)
    await svc.space(tenant, space_id)
    await svc.db.rollback()
    if install and source.registry and source.registry["reason"]:
        raise SkillError(422, "IMPORT_BLOCKED", "Publisher checks no longer pass")
    return spec, source, review


@router.post("/imports/preview")
async def preview(space_id: Identity, request: Request, actor: Interactive, svc: Service) -> JSONResponse:
    tenant = actor.tenant_id
    _, source, review = await _input(request, tenant, space_id, svc, install=False)
    await svc.space(tenant, space_id, write=True)
    return success(await imports.preview(svc.db, tenant, space_id, source, review))


@router.post("/imports/install")
async def install(space_id: Identity, request: Request, actor: Interactive, svc: Service, key: Key = None) -> JSONResponse:
    tenant = actor.tenant_id
    key = idempotency_key(key)
    spec, _, review = await _input(request, tenant, space_id, svc, install=True)
    if not review or not spec.expected:
        raise SkillError(422, "IMPORT_PREVIEW_REQUIRED", "Choose exactly one reviewed skill")
    approval = imports.Approval(spec.expected, review.metadata)
    return success(await svc.install(tenant, space_id, review.package, False, key, approval=approval), 202)


@router.get("/versions/{version_id}/inspection")
async def inspection(space_id: Identity, version_id: Identity, actor: Interactive, svc: Service) -> JSONResponse:
    tenant = actor.tenant_id
    imports.require(tenant)
    await svc.space(tenant, space_id)
    version = await svc.version(tenant, space_id, version_id)
    return success(await imports.stored(svc.db, tenant, space_id, version))
