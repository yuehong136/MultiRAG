"""The gateway's /v1/videos API. A key owns its jobs, their idempotency keys and their bytes."""

import asyncio
import base64
import binascii
import logging
import re
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import GatewayKey, GatewayModelSetting, VideoJob
from api.media.video_frames import video_frame
from api.media.video_jobs import VideoJobs, VideoLimits, VideoOwner, video_content, video_view
from api.model_gateway import errors
from api.model_gateway.catalog import VIDEO_GENERATION, ModelUnavailable, UpstreamTarget, resolve_upstream
from api.model_gateway.limits import Limiter, Limits, Subject
from api.model_gateway.multipart import Field, read_form
from api.model_gateway.pricing import CUSTOM
from api.model_gateway.relay import REQUEST_ID_HEADER, Relay, caller_credential, key_subject, model_subject, read_json, request_id_of
from api.model_gateway.store import Caller, GatewayStore, RequestLogEntry, ResolvedModel, SessionFactory, record_in_session
from api.model_gateway.usage import Usage
from common.app_config import ModelGatewayConfig
from common.video_protocol import MAX_FRAME_BYTES, VideoError, VideoSpec, VideoTarget, default_video_size, is_video_size

logger = logging.getLogger(__name__)
VIDEOS = "videos"


def _target(target: UpstreamTarget) -> VideoTarget:
    return VideoTarget(target.factory, target.model_name, target.api_key, target.base_url)


def _owner(caller: Caller) -> VideoOwner:
    return VideoOwner("gateway", caller.tenant_id, caller.key_id, caller.key_name)


def _token_rate(model: ResolvedModel) -> Decimal | None:
    # Video operations report an aggregate. A split between differently priced input and
    # output tokens cannot be inferred, nor can a CNY price be used as a dollar price.
    price = model.price
    if price and price.source == CUSTOM and price.base.input == price.base.output:
        return price.base.input
    return None


async def _receipt(db: AsyncSession, job: VideoJob) -> None:
    failed = job.state in ("failed", "expired", "unknown")
    details = {"video": {"seconds": job.seconds, "size": job.size, "status": job.state}}
    entry = RequestLogEntry(
        id=job.id,
        tenant_id=job.tenant_id,
        key_id=job.owner_id,
        key_name=(job.key_name or "")[:128],
        endpoint=VIDEOS,
        model=job.call_name[:128],
        upstream_model_id=job.model_id,
        upstream_model_name=job.model_name,
        status_code=502 if failed else 200,
        error_type="upstream_error" if failed else None,
        error_code=job.error_code if failed else None,
        started_at=job.created_at,
        duration_ms=max(0, int((job.updated_at - job.created_at).total_seconds() * 1000)),
        usage=Usage(total_tokens=job.total_tokens, details=details, source="reported" if job.total_tokens is not None else "unavailable"),
        reported_cost=job.cost_usd,
    )
    await record_in_session(db, entry)


def gateway_video_jobs(sessions: SessionFactory, limiter: Limiter) -> VideoJobs:
    async def resolve(job: VideoJob) -> VideoTarget:
        async with sessions() as db:
            try:
                return _target(await resolve_upstream(db, job.tenant_id, job.model_id, VIDEO_GENERATION))
            except ModelUnavailable:
                raise VideoError("video_model_unavailable", 404) from None

    async def notify(job: VideoJob) -> None:
        # Only minute counters live here. The authoritative quota check reads the receipt
        # committed with the job, including a restart or a different worker's settlement.
        if not job.total_tokens:
            return
        async with sessions() as db:
            key_tpm = await db.scalar(select(GatewayKey.tpm_limit).where(GatewayKey.id == job.owner_id, GatewayKey.tenant_id == job.tenant_id))
            model_tpm = await db.scalar(select(GatewayModelSetting.tpm_limit).where(GatewayModelSetting.tenant_id == job.tenant_id, GatewayModelSetting.model_id == job.model_id))
        subjects = []
        if key_tpm:
            subjects.append(Subject("key", job.owner_id, "this API key", Limits(tpm=key_tpm)))
        if model_tpm:
            subjects.append(Subject("model", job.model_id, job.call_name, Limits(tpm=model_tpm)))
        if subjects:
            await limiter.settle(job.id, subjects, job.total_tokens)

    return VideoJobs(sessions, "gateway", resolve, settle=_receipt, notify=notify)


def _inline(value: Any) -> bytes:
    if not isinstance(value, str):
        raise VideoError("invalid_video_frame")
    prefix, _, encoded = value.partition(",")
    if prefix not in ("data:image/jpeg;base64", "data:image/png;base64", "data:image/webp;base64"):
        raise VideoError("invalid_video_frame")
    if len(encoded) > (MAX_FRAME_BYTES + 2) // 3 * 4:
        raise VideoError("video_frame_too_large", 413)
    try:
        return base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise VideoError("invalid_video_frame") from None


async def _request(request: Request, config: ModelGatewayConfig) -> tuple[str, str, VideoSpec, bool]:
    mime = request.headers.get("content-type", "").split(";")[0].strip().lower()
    frame = None
    payload: dict[str, Any] = {}
    if mime == "multipart/form-data":
        form = await read_form(request, config.max_image_request_bytes)
        try:
            for name, value in form.parts:
                if name in payload or (name == "input_reference" and frame is not None):
                    raise VideoError("invalid_video_parameters")
                if isinstance(value, Field) and name != "input_reference":
                    try:
                        payload[name] = value.data.decode("utf-8")
                    except UnicodeDecodeError:
                        raise VideoError("invalid_video_parameters") from None
                elif name == "input_reference" and not isinstance(value, Field):
                    await value.seek(0)
                    frame = await value.read(MAX_FRAME_BYTES + 1)
                else:
                    raise VideoError("invalid_video_frame")
        finally:
            await form.close()
    elif mime in ("", "application/json"):
        payload = await read_json(request, config.max_image_request_bytes)
        if "input_reference" in payload:
            frame = await asyncio.to_thread(_inline, payload.pop("input_reference"))
    else:
        raise errors.unsupported_media_type("JSON or multipart/form-data")
    name, prompt = payload.pop("model", None), payload.pop("prompt", None)
    explicit_size = "size" in payload
    seconds, size = payload.pop("seconds", 5), payload.pop("size", "1280x720")
    if isinstance(seconds, str) and seconds in ("5", "10"):
        seconds = int(seconds)
    if payload or not isinstance(name, str) or not name.strip() or len(name) > 512 or not isinstance(prompt, str) or type(seconds) is not int or not is_video_size(size):
        raise VideoError("invalid_video_parameters")
    if any("\x00" in value or re.search(r"[\ud800-\udfff]", value) for value in (name, prompt)):
        raise VideoError("invalid_video_parameters")
    request_key = request.headers.get("idempotency-key", request_id_of(request))
    spec = VideoSpec(prompt.strip(), seconds, size, await asyncio.to_thread(video_frame, frame) if frame is not None else None)
    return request_key, name, spec, explicit_size


def _json(request: Request, body: dict[str, Any], status: int = 200) -> JSONResponse:
    headers = {REQUEST_ID_HEADER: request_id_of(request), "cache-control": "private, no-store"}
    if status == 202:
        headers["location"] = f"/v1/videos/{body['id']}"
    return JSONResponse(content=body, status_code=status, headers=headers)


def mount(app: FastAPI, store: GatewayStore, limiter: Limiter, config: ModelGatewayConfig, jobs: VideoJobs) -> None:
    async def authenticate(request: Request) -> Caller:
        return await store.authenticate(caller_credential(request))

    @app.post("/v1/videos")
    async def create(request: Request) -> JSONResponse:
        caller = await authenticate(request)
        owner = _owner(caller)
        request_key, name, spec, explicit_size = await _request(request, config)
        deployments = await store.resolve_deployments(caller, name, VIDEO_GENERATION)
        if not explicit_size:
            # Resolve aliases first. Never silently change the chosen resolution across a mixed pool.
            defaults = {default_video_size(_target(item.upstream)) for item in deployments}
            if len(defaults) != 1:
                raise VideoError("invalid_video_parameters")
            spec = replace(spec, size=defaults.pop())
        if prior := await jobs.replay(owner, request_key, name, spec):
            return _json(request, video_view(prior), 202)
        relay: Relay = request.app.state.relay
        model = relay.router.plan(deployments)[0]
        entry = RequestLogEntry(
            id=request_id_of(request),
            tenant_id=caller.tenant_id,
            key_id=caller.key_id,
            key_name=caller.key_name,
            endpoint=VIDEOS,
            started_at=datetime.now(UTC),
            model=name[:128],
            upstream_model_id=model.model_id,
            upstream_model_name=model.upstream.model_name,
        )
        subjects = [subject for subject in (await key_subject(store, caller, entry, {}, None), model_subject(model)) if subject is not None]
        if subjects:
            await limiter.admit(entry.id, subjects)
        try:
            limits = VideoLimits(owner=caller.limits.max_parallel or 3, model=model.limits.max_parallel)
            job = await jobs.submit(owner, request_key, model.model_id, name, _target(model.upstream), spec, token_rate=_token_rate(model), limits=limits)
        finally:
            if subjects:
                try:
                    await limiter.settle(entry.id, subjects, None)
                except Exception as exc:
                    logger.warning("Video slot release failed request=%s error=%s", entry.id, type(exc).__name__)
        return _json(request, video_view(job), 202)

    @app.get("/v1/videos")
    async def history(request: Request) -> JSONResponse:
        owner = _owner(await authenticate(request))
        raw = request.query_params.get("limit", "20")
        if not re.fullmatch(r"[1-9][0-9]?", raw) or int(raw) > 50:
            raise VideoError("invalid_video_limit")
        limit = int(raw)
        page = await jobs.history(owner, limit + 1, request.query_params.get("after"))
        data = [video_view(item) for item in page[:limit]]
        return _json(request, {"object": "list", "data": data, "has_more": len(page) > limit, "first_id": data[0]["id"] if data else None, "last_id": data[-1]["id"] if data else None})

    @app.get("/v1/videos/{video_id}")
    async def detail(request: Request, video_id: str) -> JSONResponse:
        return _json(request, video_view(await jobs.read(_owner(await authenticate(request)), video_id)))

    @app.post("/v1/videos/{video_id}/cancel")
    async def cancel(request: Request, video_id: str) -> JSONResponse:
        return _json(request, video_view(await jobs.cancel(_owner(await authenticate(request)), video_id)))

    @app.delete("/v1/videos/{video_id}")
    async def delete(request: Request, video_id: str) -> JSONResponse:
        await jobs.remove(_owner(await authenticate(request)), video_id)
        return _json(request, {"id": video_id, "object": "video.deleted", "deleted": True})

    @app.get("/v1/videos/{video_id}/content")
    @app.head("/v1/videos/{video_id}/content")
    async def content(request: Request, video_id: str) -> Response:
        job = await jobs.read(_owner(await authenticate(request)), video_id)
        response = video_content(job).response(request.headers.get("range"), head=request.method == "HEAD", download=True)
        response.headers[REQUEST_ID_HEADER] = request_id_of(request)
        return response
