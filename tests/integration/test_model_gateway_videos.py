"""Two data planes, a real per-key ledger and an isolated object store. Only the paid vendor is replaced."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from api.db.db_models import GatewayDailyUsage, VideoJob
from common import resources, video_providers
from common.app_config import get_app_config
from common.video_protocol import VideoProgress, VideoSpec, VideoTarget
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import _image
from tests.support.document_image_read_service import image_resources as image_resources
from tests.support.model_gateway import MANAGEMENT_PREFIX as PREFIX
from tests.support.model_gateway import data_plane, logs, management, register_model

pytestmark = pytest.mark.integration


def test_video_key_scope_lease_and_settlement_across_gateway_restarts(image_resources: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    engine = image_resources["engine"]
    owner = image_resources["ids"]["owner"]
    model = "doubao-seedance-2-5-260628"
    settings = get_app_config().model_gateway
    monkeypatch.setattr(settings, "health_check_interval_seconds", 0.0)
    monkeypatch.setattr(settings, "price_map_refresh_hours", 0.0)
    with Session(engine) as db:
        model_id = register_model(db, owner, "VolcEngine", model, "video_generation", "", "test-ark-only")
        chat = register_model(db, owner, "OpenAI", "gpt-5.4", "chat", "", "test-chat-only")
        db.commit()
    with management(engine, owner) as admin:
        models = {item["model_id"]: item for item in admin.get(f"{PREFIX}/catalog").json()["data"]["models"]}
        assert models[model_id]["endpoints"] == ["videos"]
        policy = {"max_parallel_requests": 1, "input_cost_per_token": "0.001", "output_cost_per_token": "0.001"}
        updated = admin.patch(f"{PREFIX}/catalog/models/{model_id}", json=policy)
        assert updated.status_code == 200, updated.text

        def key(name: str, models: list[str], **fields: Any) -> dict[str, str]:
            response = admin.post(f"{PREFIX}/keys", json={"name": name, "allowed_model_ids": models, **fields})
            assert response.status_code in (200, 201)
            return {"Authorization": "Bearer " + response.json()["data"]["key"]}

        allowed = key("clip", [model_id, chat], quotas=[{"window": "day", "unit": "usd", "limit": 0.01}])
        other = key("another", [model_id])
        denied = key("text-only", [chat])

    events = []
    payload = b"\x00\x00\x00\x18ftypisom" + b"X" * 128

    class Vendor:
        async def verify(self) -> None:
            pytest.fail("Generating a video should not run a connection probe")

        async def submit(self, spec: VideoSpec) -> VideoProgress:
            events.append("submit")
            if spec.prompt == "with frame":
                assert spec.first_frame and spec.first_frame.data == _image("PNG")
            return VideoProgress("upstream-private-" + uuid4().hex, "queued")

        async def poll(self, operation_id: str) -> VideoProgress:
            events.append("poll")
            if events.count("poll") > 1:
                return VideoProgress(operation_id, "succeeded", self.stream, 500, Decimal("9.99"))
            return VideoProgress(operation_id, "succeeded", self.stream, 50)

        async def stream(self) -> AsyncIterator[bytes]:
            events.append("content")
            if events.count("content") == 1:
                raise OSError("interrupted after settlement")
            yield payload

        async def cancel(self, operation_id: str) -> VideoProgress:
            events.append("cancel")
            return VideoProgress(operation_id, "cancelled")

        async def aclose(self) -> None:
            pass

    def client(target: VideoTarget) -> Vendor:
        assert target.key == "test-ark-only" and target.model == model
        return Vendor()

    monkeypatch.setattr(video_providers, "get_client", client)

    def no_network(request: httpx.Request) -> httpx.Response:
        pytest.fail("Unexpected generic gateway request")

    transport = httpx.MockTransport(no_network)
    path = "/v1/videos"
    options = {"model": model, "prompt": "blue sunrise", "seconds": 10, "size": "720x1280"}
    headers = {**allowed, "Idempotency-Key": "clip-1234"}
    # A standalone gateway does not initialize document stores or an application signing key.
    storage = image_resources["storage"]
    storage_calls = []

    def isolated_storage(*, require_crypto: bool) -> Any:
        assert require_crypto
        storage_calls.append(1)
        return storage

    monkeypatch.setattr(resources, "_state", {})
    monkeypatch.setattr(resources, "_media_storage", None)
    monkeypatch.setattr(resources, "_create_storage", isolated_storage)
    with data_plane(engine, transport) as first, data_plane(engine, transport) as second:
        assert first.get(path).status_code == 401
        assert first.post(path, headers=denied, json=options).status_code == 403
        assert next(row for row in first.get("/v1/models", headers=allowed).json()["data"] if row["id"] == model)["architecture"]["modality"] == "text+image->video"
        for extra in ({"size": "1920x1080"}, {"seconds": True}, {"input_reference": "https://example.org/video.jpg"}, {"token": "data"}):
            assert first.post(path, headers=headers, json={**options, **extra}).status_code == 422
        assert not events and not storage_calls
        created = first.post(path, headers=headers, json=options)
        assert created.status_code == 202, created.text
        job_id = created.json()["id"]
        url = f"{path}/{job_id}"
        assert created.headers["location"] == url and created.json()["status"] == "queued"
        assert all(item not in created.text for item in ("upstream-private", "test-ark-only", "blue sunrise"))
        assert second.post(path, headers=headers, json=options).json()["id"] == job_id
        assert second.post(path, headers=headers, json={**options, "seconds": 5}).status_code == 409
        assert second.post(path, headers=other, json=options).status_code == 429
        assert second.get(url, headers=other).status_code == 404
        assert second.get(url + "/content", headers=other).status_code == 404
        assert second.post(url + "/cancel", headers=other).status_code == 404
        assert second.delete(url, headers=other).status_code == 404
        assert first.get(path, headers=other).json()["data"] == []
        assert first.get(url + "/content", headers=allowed).status_code == 409
        assert first.delete(url, headers=allowed).status_code == 409
        assert events == ["submit"]
        assert storage_calls == [1] and not resources.is_initialized()

        with Session(engine) as db:
            db.execute(update(VideoJob).where(VideoJob.id == job_id).values(next_poll_at=datetime.now(UTC) - timedelta(seconds=10)))
            db.commit()
        assert second.portal
        second.portal.call(second.app.state.video_jobs.refresh, job_id)
        failed = first.get(url, headers=allowed).json()
        assert (failed["status"], failed["total_tokens"], failed["cost_usd"]) == ("copy_failed", 50, 0.05)
        with Session(engine) as db:
            db.execute(update(VideoJob).where(VideoJob.id == job_id).values(next_poll_at=datetime.now(UTC) - timedelta(seconds=10)))
            db.commit()
        assert first.portal
        first.portal.call(first.app.state.video_jobs.refresh, job_id)
        detail = first.get(url, headers=allowed).json()
        assert (detail["status"], detail["total_tokens"], detail["cost_usd"]) == ("succeeded", 50, 0.05)
        assert events == ["submit", "poll", "content", "poll", "content"]
        receipt = next(row for row in logs(engine) if row.id == job_id)
        assert (receipt.endpoint, receipt.total_tokens, receipt.cost) == ("videos", 50, Decimal("0.05"))
        assert receipt.usage_details == {"video": {"seconds": 10, "size": "720x1280", "status": "succeeded"}}
        with Session(engine) as db:
            row = db.scalars(select(GatewayDailyUsage).where(GatewayDailyUsage.key_id == receipt.key_id)).one()
            assert row.api_requests == 1 and row.spend == Decimal("0.05") and row.image_spend == 0
            job = db.get_one(VideoJob, job_id)
            assert job.prompt is None and job.frame_id is None
        # This worker admitted the submission, the other worker settled it. Cached quota must not win.
        assert first.post(path, headers=headers, json=options).json()["id"] == job_id
        assert first.post(path, headers=allowed, json=options).status_code == 429
        assert first.post("/v1/chat/completions", headers=allowed, json={"model": "gpt-5.4", "messages": []}).status_code == 429
        assert first.get(path, headers=allowed).json()["last_id"] == job_id
        assert second.get(url + "/content", headers=allowed).content == payload
        assert first.head(url + "/content", headers=allowed).headers["content-length"] == str(len(payload))
        assert first.get(url + "/content", headers={**allowed, "range": "bytes=4-7"}).content == b"ftyp"
        assert first.delete(url, headers=allowed).status_code == 200
        assert second.get(url, headers=allowed).status_code == 404
        assert second.post(path, headers=headers, json=options).status_code == 409
        assert events == ["submit", "poll", "content", "poll", "content"]

    with data_plane(engine, transport) as restarted:
        response = restarted.post(path, headers=other, data={"model": model, "prompt": "with frame", "seconds": "5"}, files={"input_reference": ("frame.png", _image("PNG"), "image/png")})
        assert response.status_code == 202, response.text
        cancel_url = path + "/" + response.json()["id"]
        assert restarted.post(cancel_url + "/cancel", headers=other).json()["status"] == "cancelled"
        assert restarted.delete(cancel_url, headers=other).status_code == 200
        assert restarted.post(path, headers=allowed, json=options).status_code == 429
    assert events == ["submit", "poll", "content", "poll", "content", "submit", "cancel"]
    assert len([entry for entry in logs(engine) if entry.id == job_id]) == 1


def test_kling_preview_gateway_defaults_to_draft_and_replays_once(image_resources: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    engine, owner = image_resources["engine"], image_resources["ids"]["owner"]
    name = "kling-4.5-preview"
    settings = get_app_config().model_gateway
    monkeypatch.setattr(settings, "health_check_interval_seconds", 0.0)
    monkeypatch.setattr(settings, "price_map_refresh_hours", 0.0)
    monkeypatch.setattr(resources, "_media_storage", image_resources["storage"])
    with Session(engine) as db:
        model_id = register_model(db, owner, "Kling", name, "video_generation", "", "synthetic")
        db.commit()
    with management(engine, owner) as admin:
        response = admin.post(f"{PREFIX}/keys", json={"name": "preview", "allowed_model_ids": [model_id]})
        assert response.status_code in (200, 201)
        headers = {"Authorization": "Bearer " + response.json()["data"]["key"], "Idempotency-Key": uuid4().hex}
    sizes = []

    async def submit(_client: Any, spec: VideoSpec) -> VideoProgress:
        sizes.append(spec.size)
        return VideoProgress("upstream-id", "queued")

    monkeypatch.setattr(video_providers._Kling, "submit", submit)
    body = {"model": name, "prompt": "blue sunrise"}
    with data_plane(engine, httpx.MockTransport(lambda _: pytest.fail("Unexpected generic gateway request"))) as gateway:
        assert gateway.post("/v1/videos", headers=headers, json={**body, "size": "1280x720"}).status_code == 422
        first = gateway.post("/v1/videos", headers=headers, json=body)
        assert first.status_code == 202 and first.json()["size"] == "854x480" and first.json()["status"] == "queued"
        assert gateway.post("/v1/videos", headers=headers, json=body).json()["id"] == first.json()["id"]
        assert gateway.post(first.headers["location"] + "/cancel", headers=headers).status_code == 409
    assert sizes == ["854x480"]
