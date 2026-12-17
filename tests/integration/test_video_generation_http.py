"""Two independent pollers and a real HTTP client over the scratch database and object store."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
import requests
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session

from api.db import db_models
from api.db.db_models import TenantModel, TenantModelInstance, TenantModelProvider, VideoJob
from api.db.model_contract import MODEL_TYPE_BITS
from api.db.services.platform_videos import platform_jobs
from api.media.video_content import _CHUNK
from common import video_providers
from common.video_protocol import VideoProgress, VideoSpec, VideoTarget
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import _image
from tests.support.document_image_read_service import image_resources as image_resources
from tests.support.event_loop import run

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
    ready = http("GET", path).json()["data"]
    assert ready["status"] == "succeeded" and ready["bytes"] == len(binary)
    assert events.count("submit") == 1 and events.count("poll") == events.count("download") == 2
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
    assert http("DELETE", path).status_code == 200
    assert http("GET", path + "/content").status_code == 404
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
