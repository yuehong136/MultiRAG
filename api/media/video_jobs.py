"""Durable video state shared by the platform and gateway. Never retry a submission."""

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy import ColumnElement, Select, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import VideoJob
from api.media.model_use import hold_registration
from api.media.video_content import VideoContent, namespace, require_video_storage, transfer
from common.asyncio_utils import finish_owned_work
from common.video_protocol import MAX_FRAME_BYTES, MAX_VIDEO_BYTES, VIDEO_MODELS, VideoClient, VideoError, VideoProgress, VideoSpec, VideoTarget, is_video_size, valid_video_size

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]
ResolveVideo = Callable[[VideoJob], Awaitable[VideoTarget]]
SettleVideo = Callable[[AsyncSession, VideoJob], Awaitable[None]]
NotifyVideo = Callable[[VideoJob], Awaitable[None]]
FrameHook = Callable[[AsyncSession, str, str], Awaitable[None]]
_AWAITING = ("queued", "running", "copying", "copy_failed")
_ACTIVE = ("submitting", *_AWAITING)
_CLEANUP = ("removed", "expired")
_TERMINAL = ("succeeded", "failed", "expired", "cancelled", "unknown")
_MAX_AGE = timedelta(hours=24)
_LEASE = timedelta(minutes=4)
_POLL = timedelta(seconds=6)
_log = logging.getLogger(__name__)


def active_video_job() -> ColumnElement[bool]:
    """Only outstanding generation and delivery work needs slots and model credentials."""
    return VideoJob.next_poll_at.is_not(None) & VideoJob.state.in_(_ACTIVE)


@dataclass(frozen=True, slots=True)
class VideoLimits:
    owner: int = 3
    model: int | None = None


@dataclass(frozen=True, slots=True)
class VideoOwner:
    scope: Literal["gateway", "platform"]
    tenant_id: str
    owner_id: str
    key_name: str | None = None

    def query(self) -> Select[tuple[VideoJob]]:
        return select(VideoJob).where(VideoJob.scope == self.scope, VideoJob.owner_id == self.owner_id, VideoJob.tenant_id == self.tenant_id)


def video_view(job: VideoJob) -> dict[str, Any]:
    data = {
        "id": job.id,
        "object": "video",
        "status": job.state,
        "model": job.call_name,
        "created_at": int(job.created_at.timestamp()),
        "updated_at": int(job.updated_at.timestamp()),
        "seconds": job.seconds,
        "size": job.size,
        "error_code": job.error_code,
        "bytes": job.content_size,
        "total_tokens": job.total_tokens,
        "cost_usd": float(job.cost_usd) if job.cost_usd is not None else None,
    }
    if job.scope == "platform":
        data.update(prompt=job.prompt, model_id=job.model_id, provider=job.provider, frame_id=job.frame_id, request_id=job.request_id)
    return data


def video_content(job: VideoJob) -> VideoContent:
    if job.state != "succeeded" or not job.storage_id or not job.content_size:
        raise VideoError("video_not_ready", 409)
    return VideoContent(namespace(job.scope, job.tenant_id, job.owner_id), job.storage_id, job.content_size)


def _client(target: VideoTarget) -> VideoClient:
    from common.video_providers import get_client

    return get_client(target)


def _fingerprint(name: str, spec: VideoSpec, frame_id: str | None) -> str:
    if not spec.prompt.strip() or len(spec.prompt) > 2000 or "\x00" in spec.prompt or type(spec.seconds) is not int or spec.seconds not in (5, 10) or not is_video_size(spec.size):
        raise VideoError("invalid_video_parameters")
    signature: list[str | int | None] = [name, spec.prompt, spec.seconds, spec.size, frame_id]
    if spec.first_frame:
        if spec.first_frame.mime_type not in ("image/jpeg", "image/png") or not 0 < len(spec.first_frame.data) <= MAX_FRAME_BYTES:
            raise VideoError("invalid_video_frame")
        signature.extend([spec.first_frame.mime_type, hashlib.sha256(spec.first_frame.data).hexdigest()])
    return hashlib.sha256(json.dumps(signature).encode()).hexdigest()


async def _close(client: VideoClient) -> None:
    try:
        await finish_owned_work(client.aclose())
    except Exception as exc:
        _log.warning("Video client cleanup failed error=%s", type(exc).__name__)


class VideoJobs:
    """Database leases elect a poller. No transaction or provider credential crosses a network wait."""

    def __init__(
        self,
        sessions: SessionFactory,
        scope: Literal["gateway", "platform"],
        resolve: ResolveVideo,
        *,
        settle: SettleVideo | None = None,
        notify: NotifyVideo | None = None,
        client: Callable[[VideoTarget], VideoClient] = _client,
        hold_frame: Callable[[AsyncSession, VideoOwner, str], Awaitable[None]] | None = None,
        release_frame: FrameHook | None = None,
    ) -> None:
        self.sessions = sessions
        self.scope = scope
        self.resolve = resolve
        self.settle = settle
        self.notify = notify
        self.client = client
        self.hold_frame = hold_frame
        self.release_frame = release_frame

    async def read(self, owner: VideoOwner, job_id: str) -> VideoJob:
        async with self.sessions() as db:
            job = await db.scalar(owner.query().where(VideoJob.id == job_id, VideoJob.state != "removed"))
            if not job or job.scope != self.scope:
                raise VideoError("video_not_found", 404)
            return job

    async def history(self, owner: VideoOwner, limit: int, before: str | None) -> list[VideoJob]:
        async with self.sessions() as db:
            stmt = owner.query().where(VideoJob.scope == self.scope, VideoJob.state != "removed")
            if before:
                cursor = await db.scalar(owner.query().where(VideoJob.id == before))
                if cursor is None:
                    raise VideoError("invalid_cursor")
                stmt = stmt.where((VideoJob.created_at < cursor.created_at) | ((VideoJob.created_at == cursor.created_at) & (VideoJob.id < cursor.id)))
            return list(await db.scalars(stmt.order_by(VideoJob.created_at.desc(), VideoJob.id.desc()).limit(limit)))

    async def replay(self, owner: VideoOwner, request_id: str, name: str, spec: VideoSpec) -> VideoJob | None:
        """An idempotent replay can still read its receipt when the original job consumed the quota."""
        if owner.scope != self.scope or not re.fullmatch(r"[A-Za-z0-9_-]{8,96}", request_id):
            raise VideoError("invalid_video_request")
        fingerprint = _fingerprint(name, spec, None)
        async with self.sessions() as db:
            prior = await db.scalar(owner.query().where(VideoJob.request_id == request_id))
            if prior and (prior.state == "removed" or prior.fingerprint != fingerprint):
                raise VideoError("request_id_conflict", 409)
            return prior

    async def _reserve(
        self, owner: VideoOwner, request_id: str, model_id: str, name: str, target: VideoTarget, spec: VideoSpec, frame_id: str | None, token_rate: Decimal | None, limits: VideoLimits
    ) -> tuple[VideoJob, bool]:
        if owner.scope != self.scope or not re.fullmatch(r"[A-Za-z0-9_-]{8,96}", request_id):
            raise VideoError("invalid_video_request")
        if target.model not in VIDEO_MODELS.get(target.provider, ()):
            raise VideoError("video_model_unavailable", 404)
        if not valid_video_size(target, spec.size):
            raise VideoError("invalid_video_parameters")
        fingerprint = _fingerprint(name, spec, frame_id)
        async with self.sessions() as db:
            key = f"video:{owner.scope}:{owner.tenant_id}:{owner.owner_id}"
            await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
            existing = await db.scalar(owner.query().where(VideoJob.request_id == request_id))
            if existing:
                if existing.state == "removed" or existing.fingerprint != fingerprint or (self.scope == "platform" and existing.model_id != model_id):
                    raise VideoError("request_id_conflict", 409)
                return existing, False
            pending = owner.query().where(active_video_job())
            if (await db.execute(select(func.count()).select_from(pending.subquery()))).scalar_one() >= min(3, limits.owner):
                raise VideoError("video_queue_full", 429)
            if limits.model is not None:
                # Key and model slots remain occupied during the job, even across worker restarts.
                model_key = f"video-model:{owner.scope}:{owner.tenant_id}:{model_id}"
                await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(model_key, 0))))
                active = select(func.count()).select_from(VideoJob).where(VideoJob.tenant_id == owner.tenant_id, VideoJob.scope == owner.scope, VideoJob.model_id == model_id, active_video_job())
                if (await db.execute(active)).scalar_one() >= limits.model:
                    raise VideoError("video_queue_full", 429)
            if frame_id and self.hold_frame:
                await self.hold_frame(db, owner, frame_id)
            if not await hold_registration(db, model_id):
                raise VideoError("video_model_unavailable", 404)
            now = datetime.now(UTC)
            job = VideoJob(
                id=uuid4().hex,
                scope=owner.scope,
                tenant_id=owner.tenant_id,
                owner_id=owner.owner_id,
                key_name=owner.key_name,
                request_id=request_id,
                fingerprint=fingerprint,
                created_at=now,
                updated_at=now,
                state="submitting",
                next_poll_at=now + _LEASE,
                lease_id=uuid4().hex,
                model_id=model_id,
                provider=target.provider,
                model_name=target.model,
                call_name=name,
                token_rate=token_rate,
                prompt=spec.prompt if owner.scope == "platform" else None,
                frame_id=frame_id if owner.scope == "platform" else None,
                seconds=spec.seconds,
                size=spec.size,
            )
            db.add(job)
            await db.commit()
            return job, True

    async def submit(
        self,
        owner: VideoOwner,
        request_id: str,
        model_id: str,
        name: str,
        target: VideoTarget,
        spec: VideoSpec,
        *,
        frame_id: str | None = None,
        token_rate: Decimal | None = None,
        limits: VideoLimits = VideoLimits(),
    ) -> VideoJob:
        job, created = await self._reserve(owner, request_id, model_id, name, target, spec, frame_id, token_rate, limits)
        if not created:
            return job
        await finish_owned_work(self._execute(job, "submit", target=target, spec=spec))
        return await self.read(owner, job.id)

    async def _claim(self, job_id: str, *, cancel: bool = False) -> VideoJob | None:
        now = datetime.now(UTC)
        eligible = VideoJob.lease_id.is_(None) if cancel else VideoJob.next_poll_at <= now
        states = ("queued", "running") if cancel else (*_ACTIVE, *_CLEANUP)
        async with self.sessions() as db:
            job = await db.scalar(
                update(VideoJob)
                .where(VideoJob.id == job_id, VideoJob.scope == self.scope, VideoJob.state.in_(states), eligible)
                .values(next_poll_at=now + _LEASE, lease_id=uuid4().hex)
                .returning(VideoJob)
            )
            await db.commit()
            return job

    async def cancel(self, owner: VideoOwner, job_id: str) -> VideoJob:
        job = await self.read(owner, job_id)
        if job.state in _TERMINAL:
            return job
        if job.provider == "Kling":
            raise VideoError("video_cancel_unsupported", 409)
        claimed = await self._claim(job.id, cancel=True)
        if not claimed:
            raise VideoError("video_busy", 409)
        await finish_owned_work(self._execute(claimed, "cancel"))
        return await self.read(owner, job.id)

    async def remove(self, owner: VideoOwner, job_id: str) -> None:
        async with self.sessions() as db:
            job = await db.scalar(owner.query().where(VideoJob.id == job_id, VideoJob.state != "removed", VideoJob.scope == self.scope).with_for_update())
            if job is None:
                raise VideoError("video_not_found", 404)
            if job.state not in _TERMINAL and not (job.state == "copy_failed" and job.next_poll_at is None):
                raise VideoError("video_busy", 409)
            job.state = "removed"
            job.prompt = job.upstream_id = None
            # Hide the record first. A rollback must leave the entire published MP4 readable.
            job.next_poll_at = datetime.now(UTC) + _LEASE if job.storage_id or job.frame_id else None
            await db.commit()
        if job.next_poll_at:
            await finish_owned_work(self._purge(job))

    async def _purge(self, job: VideoJob) -> bool:
        """Retry interrupted cleanup from the durable key, even after a restart."""
        try:
            # Unpublished transfers have no final length. At most 64 chunks can exist.
            if job.storage_id:
                content = VideoContent(namespace(job.scope, job.tenant_id, job.owner_id), job.storage_id, job.content_size or MAX_VIDEO_BYTES)
                await content.remove()
            async with self.sessions() as db:
                current = await db.scalar(select(VideoJob).where(VideoJob.id == job.id, VideoJob.storage_id == job.storage_id, VideoJob.state != "succeeded").with_for_update())
                if current:
                    current.storage_id = current.content_size = None
                    if current.state in _CLEANUP:
                        current.lease_id = current.next_poll_at = None
                    if current.state == "removed" and current.frame_id:
                        frame_id, current.frame_id = current.frame_id, None
                        if self.release_frame:
                            await db.flush()
                            await self.release_frame(db, job.owner_id, frame_id)
                    await db.commit()
            return True
        except Exception as exc:
            _log.warning("Video cleanup pending job=%s error=%s", job.id, type(exc).__name__)
            return False

    async def _current(self, db: AsyncSession, claim: VideoJob) -> VideoJob | None:
        return await db.scalar(select(VideoJob).where(VideoJob.id == claim.id, VideoJob.lease_id == claim.lease_id).with_for_update())

    async def _settle(self, db: AsyncSession, job: VideoJob) -> bool:
        if job.settled_at is None:
            job.settled_at = datetime.now(UTC)
            if self.settle:
                await self.settle(db, job)
            return True
        return False

    async def _notify(self, job: VideoJob) -> None:
        if self.notify:
            try:
                await self.notify(job)
            except Exception as exc:
                # Quotas and the operation have already committed together. A transient minute
                # counter failure must never turn that transaction into a second submission.
                _log.warning("Video minute accounting unavailable job=%s error=%s", job.id, type(exc).__name__)

    async def _progress(self, claim: VideoJob, progress: VideoProgress) -> bool:
        if not re.fullmatch(r"[a-zA-Z0-9._~-]{1,512}", progress.operation_id) or (claim.upstream_id and progress.operation_id != claim.upstream_id):
            raise VideoError("video_upstream_invalid_response", 502)
        now = datetime.now(UTC)
        async with self.sessions() as db:
            job = await self._current(db, claim)
            if not job:
                return False
            job.upstream_id = progress.operation_id
            job.updated_at = now
            job.state = progress.state
            job.error_code = progress.error_code
            if job.state in ("queued", "running") and now - job.created_at >= _MAX_AGE:
                job.state, job.error_code = "expired", "video_expired"
            if job.settled_at is None:
                if progress.total_tokens is not None:
                    job.total_tokens = progress.total_tokens
                if progress.cost_usd is not None:
                    job.cost_usd = progress.cost_usd
                elif job.token_rate is not None and job.total_tokens is not None:
                    job.cost_usd = job.token_rate * job.total_tokens
            elif job.state not in ("succeeded", "expired"):
                # A stale poll during a copy retry cannot re-open or cancel a paid operation.
                raise VideoError("video_upstream_invalid_response", 502)
            first_settlement = job.state in _TERMINAL and await self._settle(db, job)
            if job.state == "succeeded":
                # The upstream already charged. Persist its ID before opening any temporary URL.
                job.state = "copying"
                # Persist a unique staging prefix before any bytes are written. A failed
                # commit of the final length can then be recovered by the next poller.
                job.storage_id = job.lease_id
                job.next_poll_at = now + _LEASE
            else:
                job.lease_id = None
                job.next_poll_at = now + _POLL if job.state in _AWAITING else None
            await db.commit()
        if first_settlement:
            await self._notify(job)
        return job.state == "copying"

    async def _transfer(self, job: VideoJob, progress: VideoProgress) -> None:
        if not progress.stream:
            raise VideoError("video_missing_content", 502)
        bucket = namespace(job.scope, job.tenant_id, job.owner_id)
        content = await transfer(bucket, progress.stream, storage_id=job.lease_id)
        async with self.sessions() as db:
            current = await self._current(db, job)
            if current:
                current.storage_id, current.content_size = content.storage_id, content.size
                current.state = "succeeded"
                current.updated_at = datetime.now(UTC)
                current.lease_id = current.next_poll_at = current.error_code = None
                await db.commit()
                return
        await content.remove()

    async def _failure(self, claim: VideoJob, error: Exception) -> None:
        now = datetime.now(UTC)
        first_settlement = False
        async with self.sessions() as db:
            job = await self._current(db, claim)
            if not job:
                return
            job.retries += 1
            job.updated_at = now
            job.lease_id = None
            if not job.upstream_id:
                before_submit = isinstance(error, VideoError) and error.code == "video_storage_unavailable"
                rejected = isinstance(error, VideoError) and 400 <= error.status < 500 and error.status != 408
                job.state = "failed" if rejected or before_submit else "unknown"
                if isinstance(error, VideoError) and error.code in ("video_storage_unavailable", "provider_quota", "invalid_video_frame"):
                    job.error_code = error.code
                else:
                    job.error_code = "video_upstream_rejected" if rejected else "outcome_unknown"
                job.next_poll_at = None
                first_settlement = await self._settle(db, job)
            elif now - job.created_at >= _MAX_AGE:
                job.state, job.error_code = "expired", "video_expired"
                job.next_poll_at = now + _LEASE if job.storage_id else None
                first_settlement = await self._settle(db, job)
            else:
                if job.state == "copying":
                    job.state = "copy_failed"
                job.error_code = "video_copy_failed" if job.state == "copy_failed" else "video_poll_failed"
                job.next_poll_at = now + timedelta(seconds=min(300, 5 * 2 ** min(job.retries, 6)))
            await db.commit()
        if first_settlement:
            await self._notify(job)
        if job.storage_id and job.storage_id == claim.lease_id:
            await self._purge(job)

    async def _execute(self, claim: VideoJob, action: str, *, target: VideoTarget | None = None, spec: VideoSpec | None = None) -> None:
        client = None
        try:
            if action != "submit" and not claim.upstream_id:
                # A crash between submission and acknowledgement must never purchase another video.
                raise VideoError("outcome_unknown", 502)
            async with asyncio.timeout(180):
                if claim.storage_id and not await self._purge(claim):
                    raise VideoError("video_storage_error", 503)
                target = target or await self.resolve(claim)
                if (target.provider, target.model) != (claim.provider, claim.model_name):
                    raise VideoError("video_model_unavailable", 404)
                client = self.client(target)
                if spec is not None:
                    await require_video_storage()
                    progress = await client.submit(spec)
                elif action == "cancel":
                    progress = await client.cancel(claim.upstream_id or "")
                else:
                    progress = await client.poll(claim.upstream_id or "")
                if await self._progress(claim, progress):
                    await self._transfer(claim, progress)
        except Exception as exc:
            _log.warning("Video operation incomplete job=%s action=%s error=%s", claim.id, action, type(exc).__name__)
            await self._failure(claim, exc)
        finally:
            if client:
                await _close(client)

    async def refresh(self, job_id: str) -> None:
        claim = await self._claim(job_id)
        if claim and claim.state in _CLEANUP:
            await self._purge(claim)
        elif claim:
            await self._execute(claim, "poll")

    async def tick(self) -> None:
        async with self.sessions() as db:
            ids = list(await db.scalars(select(VideoJob.id).where(VideoJob.scope == self.scope, VideoJob.next_poll_at <= datetime.now(UTC)).order_by(VideoJob.next_poll_at).limit(4)))
        async with asyncio.TaskGroup() as group:
            for job_id in ids:
                group.create_task(self.refresh(job_id))

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception as exc:
                _log.error("Video refresh unavailable scope=%s error=%s", self.scope, type(exc).__name__)
            await asyncio.sleep(3)
