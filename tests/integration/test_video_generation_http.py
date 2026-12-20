"""Two independent pollers and a real HTTP client over the scratch database and object store."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
import requests
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from api.db import db_models
from api.db.db_models import TenantModel, TenantModelInstance, TenantModelProvider, VideoJob
from api.db.model_contract import MODEL_TYPE_BITS
from api.db.services.platform_videos import platform_jobs
from api.media.video_content import _CHUNK, namespace
from api.media.video_jobs import VideoOwner, active_video_job
from common import video_providers
from common.video_protocol import VideoError, VideoProgress, VideoSpec, VideoTarget
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import _image
from tests.support.document_image_read_service import image_resources as image_resources
from tests.support.event_loop import run
from tests.support.registered_model import register_model

pytestmark = pytest.mark.integration


def test_video_operations_survive_restarts_without_replaying_paid_requests(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = image_http_api
    monkeypatch.setattr(db_models, "async_session_factory", async_sessionmaker(env["async_engine"], expire_on_commit=False))
    model, provider, instance = (uuid4().hex for _ in range(3))
    owner = env["ids"]["owner"]
    with Session(env["engine"]) as db:
        db.add(TenantModelProvider(id=provider, tenant_id=owner, provider_name="VolcEngine"))
        db.flush()
        db.add(TenantModelInstance(id=instance, provider_id=provider, instance_name="ark", api_key="test-secret-video"))
        db.flush()
        db.add(TenantModel(id=model, model_name="doubao-seedance-2-5-260628", provider_id=provider, instance_id=instance, model_type=MODEL_TYPE_BITS["video_generation"]))
        db.commit()
    events: list[str] = []
    binary = b"\x00\x00\x00\x18ftypisom" + b"x" * (_CHUNK + 33) + b"tail"

    class Vendor:
        async def verify(self) -> None:
            pytest.fail("Generating a video should not run a connection probe")

        async def submit(self, spec: VideoSpec) -> VideoProgress:
            events.append("submit")
            if spec.prompt == "lost":
                raise TimeoutError("test-secret-video")
            if spec.prompt == "night":
                assert spec.first_frame and spec.first_frame.data == _image("PNG")
            return VideoProgress("operation_private", "queued")

        async def poll(self, operation_id: str) -> VideoProgress:
            assert operation_id == "operation_private"
            events.append("poll")
            if events.count("submit") > 3:
                return VideoProgress(operation_id, "queued" if events.count("submit") == 4 else "running")
            if events.count("poll") == 2:
                return VideoProgress(operation_id, "running", total_tokens=999)
            return VideoProgress(operation_id, "succeeded", self.stream, 128, Decimal("0.0125"))

        async def stream(self) -> AsyncIterator[bytes]:
            events.append("download")
            yield binary[:1]
            yield binary[1 : _CHUNK + 1]
            if events.count("download") == 1:
                raise OSError("connection closed before the end")
            yield binary[_CHUNK + 1 :]

        async def cancel(self, operation_id: str) -> VideoProgress:
            events.append("cancel")
            return VideoProgress(operation_id, "cancelled")

        async def aclose(self) -> None:
            events.append("close")

    def client(target: VideoTarget) -> Vendor:
        assert target.provider == "VolcEngine" and target.key == "test-secret-video"
        return Vendor()

    monkeypatch.setattr(video_providers, "get_client", client)

    def http(method: str, path: str = "", actor: str = "owner", **kwargs: Any) -> requests.Response:
        headers = kwargs.pop("headers", {})
        if actor:
            headers["Authorization"] = "Bearer " + env["tokens"][actor]
        response = requests.request(method, env["base"] + "/api/v1/videos" + path, headers=headers, timeout=30, **kwargs)
        assert b"test-secret-video" not in response.content and b"operation_private" not in response.content
        return response

    def due(job_id: str) -> None:
        with Session(env["engine"]) as db:
            job = db.get(VideoJob, job_id)
            assert job
            job.next_poll_at = datetime.now(UTC) - timedelta(seconds=2)
            db.commit()

    uploaded = requests.post(
        env["base"] + "/api/v1/documents/upload", headers={"Authorization": "Bearer " + env["tokens"]["owner"]}, files={"file": ("frame.png", _image("PNG"), "image/png")}, timeout=30
    )
    frame = uploaded.json()["data"]["id"]
    body = {"prompt": "night", "model_id": model, "seconds": 5, "frame_id": frame, "request_id": uuid4().hex}
    assert http("GET", actor="").status_code == 401
    assert http("GET", actor="api").status_code == 403
    assert http("POST", actor="other", json=body).status_code == 404
    assert http("POST", json={**body, "frame_id": uuid4().hex}).status_code == 422
    submitted = http("POST", json=body)
    assert submitted.status_code == 202, submitted.text
    job = submitted.json()["data"]
    assert job["status"] == "queued", job
    path = "/" + job["id"]
    assert http("POST", json=body).json()["data"]["id"] == job["id"]
    assert http("POST", json={**body, "prompt": "different"}).status_code == 409
    assert http("GET", path, "other").status_code == 404
    assert http("GET", path + "/content").status_code == 409
    assert http("POST", path + "/cancel", "other").status_code == 404
    assert http("DELETE", path).status_code == 409

    async def race() -> None:
        await asyncio.gather(platform_jobs().tick(), platform_jobs().tick())

    due(job["id"])
    run(race())
    copying = http("GET", path).json()["data"]
    assert copying["status"] == "copy_failed" and copying["cost_usd"] == 0.0125
    assert events.count("poll") == 1
    with Session(env["engine"]) as db:
        row = db.get(VideoJob, job["id"])
        assert row and row.settled_at
        settled = row.settled_at
    due(job["id"])
    run(race())
    stale = http("GET", path).json()["data"]
    assert (stale["status"], stale["total_tokens"], stale["cost_usd"]) == ("copy_failed", 128, 0.0125)
    storage = env["storage"]
    bucket = namespace("platform", owner, owner)
    original_commit = AsyncSession.commit
    interrupted = []

    async def interrupt_publication(session: AsyncSession) -> None:
        for row in session.dirty:
            if isinstance(row, VideoJob) and row.id == job["id"] and row.state == "succeeded":
                interrupted.append(row.storage_id)
                if len(interrupted) == 1:
                    raise OSError("publication failed before commit")
                await original_commit(session)
                raise OSError("publication committed but acknowledgment lost")
        await original_commit(session)

    with monkeypatch.context() as fault:
        fault.setattr(AsyncSession, "commit", interrupt_publication)
        due(job["id"])
        run(race())
        assert http("GET", path).json()["data"]["status"] == "copy_failed"
        assert len(interrupted) == 1
        for index in range(2):
            assert storage.get_bytes(bucket, f"{interrupted[0]}/{index}.part") is None
        due(job["id"])
        run(race())
    assert len(set(interrupted)) == 2
    ready = http("GET", path).json()["data"]
    assert ready["status"] == "succeeded" and ready["bytes"] == len(binary)
    assert (events.count("submit"), events.count("poll"), events.count("download")) == (1, 4, 3)
    with Session(env["engine"]) as db:
        row = db.get(VideoJob, job["id"])
        assert row and row.settled_at == settled
    assert http("GET", path + "/content", "other").status_code == 404
    assert http("GET", path + "/content").content == binary
    ranged = http("GET", path + "/content", headers={"Range": f"bytes={_CHUNK - 4}-{_CHUNK + 3}"})
    assert ranged.status_code == 206 and ranged.content == binary[_CHUNK - 4 : _CHUNK + 4]
    assert ranged.headers["Content-Range"] == f"bytes {_CHUNK - 4}-{_CHUNK + 3}/{len(binary)}"
    assert http("GET", path + "/content", headers={"Range": "bytes=-4"}).content == b"tail"
    assert http("GET", path + "/content", headers={"Range": "bytes=999999999-"}).status_code == 416
    assert http("HEAD", path + "/content").headers["Content-Length"] == str(len(binary))
    assert http("GET").json()["data"]["items"] == [ready]
    assert http("DELETE", path, "other").status_code == 404

    async def reject_delete(session: AsyncSession) -> None:
        raise OSError("deletion not committed")

    with monkeypatch.context() as fault:
        fault.setattr(AsyncSession, "commit", reject_delete)
        with pytest.raises(OSError, match="deletion not committed"):
            run(platform_jobs().remove(VideoOwner("platform", owner, owner), job["id"]))
    assert http("GET", path + "/content").content == binary
    original_remove = storage.rm

    def partial_remove(bucket_name: str, key: str) -> Any:
        if key == f"{interrupted[1]}/1.part":
            raise OSError("temporary storage interruption")
        return original_remove(bucket_name, key)

    with monkeypatch.context() as fault:
        fault.setattr(storage, "rm", partial_remove)
        assert http("DELETE", path).status_code == 200
    assert http("GET", path + "/content").status_code == 404
    assert storage.get_bytes(bucket, f"{interrupted[1]}/0.part") is None
    assert storage.get_bytes(bucket, f"{interrupted[1]}/1.part") == binary[_CHUNK:]
    with Session(env["engine"]) as db:
        row = db.get_one(VideoJob, job["id"])
        assert row.state == "removed" and row.next_poll_at and row.frame_id == frame
        assert not db.scalar(select(VideoJob.id).where(VideoJob.id == row.id, active_video_job()))
    due(job["id"])
    run(race())
    assert storage.get_bytes(bucket, f"{interrupted[1]}/1.part") is None
    with Session(env["engine"]) as db:
        row = db.get_one(VideoJob, job["id"])
        assert row.next_poll_at is row.storage_id is row.content_size is row.frame_id is None
    assert events.count("poll") == 4
    assert http("POST", json=body).status_code in (409, 422)
    second = {"request_id": uuid4().hex, "model_id": model, "prompt": "cancel"}
    pending = http("POST", json=second).json()["data"]
    for _ in range(2):
        assert http("POST", "/" + pending["id"] + "/cancel").json()["data"]["status"] == "cancelled"
    assert events.count("cancel") == 1
    lost = {"request_id": uuid4().hex, "model_id": model, "prompt": "lost"}
    for _ in range(2):
        assert http("POST", json=lost).json()["data"]["status"] == "unknown"
    assert events.count("submit") == 3

    for state in ("queued", "running"):
        request = {"request_id": uuid4().hex, "model_id": model, "prompt": state}
        waiting = http("POST", json=request).json()["data"]
        with Session(env["engine"]) as db:
            row = db.get_one(VideoJob, waiting["id"])
            row.created_at = datetime.now(UTC) - timedelta(hours=25)
            row.next_poll_at = datetime.now(UTC) - timedelta(seconds=1)
            db.commit()
        run(race())
        expired = http("POST", json=request).json()["data"]
        assert (expired["status"], expired["error_code"]) == ("expired", "video_expired")
        with Session(env["engine"]) as db:
            row = db.get_one(VideoJob, waiting["id"])
            assert row.settled_at and row.next_poll_at is row.lease_id is None
    assert events.count("submit") == 5 and events.count("poll") == 6


def test_kling_size_limits_quota_and_idempotency(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = image_http_api
    monkeypatch.setattr(db_models, "async_session_factory", async_sessionmaker(env["async_engine"], expire_on_commit=False))
    with Session(env["engine"]) as db:
        ids = [
            register_model(db, tenant_id=env["ids"]["owner"], provider_name="Kling", model_name=model, model_types=("video_generation",), api_key="synthetic").id
            for model in ("kling-4.0", "kling-4.0-flash", "kling-4.5-preview")
        ]
        db.commit()
    sizes = []

    async def reject(_self: Any, spec: VideoSpec) -> VideoProgress:
        sizes.append(spec.size)
        raise VideoError("provider_quota", 429)

    monkeypatch.setattr(video_providers._Kling, "submit", reject)
    url = env["base"] + "/api/v1/videos"
    headers = {"Authorization": "Bearer " + env["tokens"]["owner"]}
    payload = {"model_id": ids[1], "request_id": uuid4().hex, "size": "3840x2160", "prompt": "sunrise"}
    assert requests.post(url, headers=headers, json=payload, timeout=10).status_code == 422
    assert requests.post(url, headers=headers, json={**payload, "model_id": ids[2], "size": "1280x720"}, timeout=10).status_code == 422
    assert requests.get(url, headers=headers, timeout=10).json()["data"]["items"] == []
    for model_id, size in zip(ids, ("3840x2160", "1280x720", "854x480"), strict=True):
        body = {**payload, "model_id": model_id, "request_id": uuid4().hex, "size": size}
        if model_id == ids[2]:
            del body["size"]
        response = requests.post(url, headers=headers, json=body, timeout=10)
        assert response.status_code == 202
        job = response.json()["data"]
        assert job["status"] == "failed" and job["error_code"] == "provider_quota" and job["size"] == size
        assert requests.post(url, headers=headers, json=body, timeout=10).json()["data"]["id"] == job["id"]
        with Session(env["engine"]) as db:
            assert db.get_one(VideoJob, job["id"]).error_code == "provider_quota"
    assert sizes == ["3840x2160", "1280x720", "854x480"]
