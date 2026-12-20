"""Authenticated Studio contract over PostgreSQL, private storage and FFmpeg."""

import time
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Event
from typing import Any

import pytest
from PIL import Image
from sqlalchemy.orm import Session

from api.db.db_models import StudioShoot, TenantModel, TenantModelInstance, TenantModelProvider
from api.db.model_contract import MODEL_TYPE_BITS
from api.db.services import studio_adapters, studio_assets, studio_runner
from api.media.studio_protocol import StudioError
from common.app_config import get_app_config
from common.image_providers import GeneratedImage, ImageResult
from tests.integration.test_creative_assets import picture
from tests.support.creative_studio import Workbench, key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration
Json = dict[str, Any]


class Bench(Workbench):
    def __init__(self, env: Json, patch: pytest.MonkeyPatch) -> None:
        super().__init__(env, patch)
        self.path = self.start()
        self.runs = self.path + "/shoots"
        rev = self.data("GET", self.path)["revision"]
        self.clip, self.layer, self.shot = key(), key(), key()
        self.image = self.upload("red")
        take = key()
        doc = rev["document"]
        doc["board"]["layers"] = [{"kind": "image", "asset_id": self.image, "id": self.layer}]
        doc["shots"] = [{"id": self.shot, "title": "Editor", "takes": [{"id": take, "asset_id": self.image}]}]
        doc["clips"] = [{"id": self.clip, "shot_id": self.shot, "take_id": take, "fit": "cover", "frames": 72}]
        self.rev = self.save(self.path, rev)
        self.match = {"If-Match": '"' + self.rev["id"] + '"'}
        self.initial: Json = {"revision_id": self.rev["id"], "target_id": self.clip, "variants": [{}], "action": "frame", "start": 20, "end": 21, "frame": 20}

    def upload(self, color: str) -> str:
        item = self.data("POST", self.path + "/uploads", 201, files={"file": ("frame.png", picture(color), "image/png")}, headers={"Idempotency-Key": key()})
        return str(item["id"])

    def model(self, video: bool = False) -> str:
        model, instance, provider = key(), key(), key()
        with Session(self.env["engine"]) as db:
            db.add(TenantModelProvider(id=provider, tenant_id=self.env["ids"]["owner"], provider_name="VolcEngine" if video else "OpenAI"))
            db.flush()
            db.add(TenantModelInstance(id=instance, provider_id=provider, instance_name="trial", api_key="test-only-secret"))
            db.flush()
            db.add(
                TenantModel(
                    id=model,
                    provider_id=provider,
                    instance_id=instance,
                    model_name="doubao-seedance-2-5-flash-261115" if video else "gpt-image-2.5-flare",
                    model_type=MODEL_TYPE_BITS["video_generation" if video else "image_generation"],
                )
            )
            db.commit()
        get_app_config().creative_studio.trial_models[model] = frozenset(["pair", "first", "references"] if video else ["mask", "whole", "markup"])
        return model

    def quote(self, payload: Json, request: str | None = None) -> Json:
        return self.data("POST", self.runs, 201, headers={**self.match, "Idempotency-Key": request or key()}, json=payload)

    def approve(self, offer: Json, payload: Json, expected: int = 202, request: str | None = None, **overrides: Any) -> Json:
        cost = offer["scope"]["cost"]
        body = {
            "direction": payload,
            "proof": offer["proof"],
            "max_calls": cost["calls"],
            "currency": cost["currency"],
            "budget_micros": cost["amount_micros"],
            "accept_metered": True,
            "accept_unknown": True,
            **overrides,
        }
        r = self.request("POST", self.runs + "/" + offer["id"] + "/approve", expected, headers={**self.match, "Idempotency-Key": request or key()}, json=body)
        return r.json().get("data", r.json())

    def wait(self, job: Json) -> Json:
        for _ in range(180):
            status = self.data("GET", self.runs + "/" + job["id"])
            if status["state"] not in ("queued", "running"):
                return status
            time.sleep(0.08)
        pytest.fail("receipt timeout")

    def recent(self) -> Json:
        return self.data("GET", self.runs + "?branch_id=" + self.rev["branch_id"])


def test_materialization_and_scope(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Bench(image_http_api, monkeypatch)
    frame = b.path + "/revisions/" + b.rev["id"] + "/frames/" + b.clip
    b.request("GET", frame + "?frame=0", 404, actor="other")
    b.request("GET", frame + "?frame=72", 422)
    with Image.open(BytesIO(b.request("GET", frame + "?frame=20").content)) as im:
        assert im.size == (1280, 720) and (color := im.getpixel((300, 300))) and isinstance(color, tuple) and color[0] > 230
    b.request("POST", b.runs, 428, headers={"Idempotency-Key": key()}, json=b.initial)
    b.request("POST", b.runs, 404, headers={**b.match, "Idempotency-Key": key()}, json=b.initial, actor="other")
    k = key()
    offer = b.quote(b.initial, k)
    assert b.quote(b.initial, k) == offer and not b.recent()["items"]
    b.request("GET", b.runs + "/" + offer["id"], 404, actor="other")
    assert b.approve(offer, b.initial, 409, max_calls=1)["detail"] == "budget_changed"
    k = key()
    b.approve(offer, b.initial, request=k)
    b.approve(offer, b.initial, request=k)
    assert b.approve(offer, b.initial, 409)["detail"] == "already_approved"
    assert b.wait(offer)["state"] == "complete"
    camera = {**b.initial, "action": "camera", "start": 10, "end": 22, "keys": [{"at": 10, "x": 500, "y": 500, "zoom": 100}, {"at": 21, "x": 300, "y": 400, "zoom": 125}]}
    result = b.wait(b.approve(b.quote(camera), camera))
    assert result["state"] == "complete", result
    shots = b.recent()
    assert len(shots["items"]) == 2 and len(shots["assets"]) == 2
    assert next(a for a in shots["assets"] if a["kind"] == "video")["properties"]["frames"] == 12
    assert b.data("GET", b.path)["revision"] == b.rev
    picture1, picture2 = b.upload("blue"), b.upload("green")
    layout = {**b.initial, "action": "layout", "target_id": b.layer, "start": 0, "frame": 0, "end": 1, "variants": [{"picture_id": picture1}, {"picture_id": picture2}]}
    result = b.wait(b.approve(b.quote(layout), layout))
    assert len(result["items"]) == 2 and result["state"] == "complete"
    assert len(b.recent()["assets"]) == 4


def test_preflight_expiry_revocation_and_stale_commit(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Bench(image_http_api, monkeypatch)
    model = b.model()
    spec = {**b.initial, "action": "edit", "model_id": model, "variants": [{"prompt": "private instruction"}]}
    offer = b.quote(spec)
    assert "private" not in str(offer) and b.data("GET", "/creative/shoots")["items"][0]["id"] == model
    assert b.approve(offer, spec, 409, accept_metered=False, accept_unknown=False)["detail"] == "approval_required"
    assert b.approve(offer, {**spec, "variants": [{"prompt": "tamper"}]}, 409)["detail"] == "request_conflict"
    with Session(b.env["engine"]) as session:
        row = session.get(StudioShoot, offer["id"])
        assert row and "private" not in str(row.scope)
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    assert b.approve(offer, spec, 409)["detail"] == "plan_expired"
    offer = b.quote(spec)
    flags = get_app_config().creative_studio.trial_models
    old = flags.pop(model)
    assert b.approve(offer, spec, 409)["detail"] == "route_unavailable"
    flags[model] = old
    b.rev["document"]["clips"][0]["locked"] = True
    updated = b.save(b.path, b.rev)
    assert b.approve(offer, spec, 412)["detail"] == "revision_changed"
    b.request("POST", b.runs, 409, json={**spec, "revision_id": updated["id"]}, headers={"If-Match": '"' + updated["id"] + '"', "Idempotency-Key": key()})
    assert not b.recent()["items"]


def test_unknown_and_partial(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Bench(image_http_api, monkeypatch)
    model = b.model()
    count = []
    spec = {**b.initial, "action": "edit", "model_id": model, "variants": [{"prompt": "private x"}, {"prompt": "private y"}]}

    async def edit(*args: Any) -> ImageResult:
        count.append(1)
        raise TimeoutError("private details")

    monkeypatch.setattr(studio_adapters, "edit", edit)
    job = b.wait(b.approve(b.quote(spec), spec))
    assert job["state"] == "uncertain" and "private" not in str(job)
    assert [i["state"] for i in job["items"]] == ["uncertain", "stopped"]
    b.request("POST", b.runs + "/" + job["id"] + "/collect", 409)
    again = b.quote(spec)
    assert again["scope"]["previous_unknown"] and b.approve(again, spec, 409)["detail"] == "check_previous"
    assert len(count) == 1


def test_stop_and_recover_copy(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Bench(image_http_api, monkeypatch)
    spec = {**b.initial, "action": "edit", "model_id": b.model(), "variants": [{"prompt": "one"}, {"prompt": "two"}]}
    entered, release = Event(), Event()
    calls = []

    async def edit(*args: Any) -> ImageResult:
        calls.append(1)
        entered.set()
        import asyncio

        assert await asyncio.to_thread(release.wait, 10)
        return ImageResult([GeneratedImage(picture("blue"), "image/png")])

    monkeypatch.setattr(studio_adapters, "edit", edit)
    job = b.approve(b.quote(spec), spec)
    assert entered.wait(6)
    try:
        assert b.data("POST", b.runs + "/" + job["id"] + "/stop")["stopping"]
    finally:
        release.set()
    assert b.wait(job)["state"] == "partial"
    assert len(calls) == 1

    async def missing(*args: Any, **kwargs: Any) -> Json:
        raise StudioError("storage_failed", 503)

    one = {**spec, "variants": [spec["variants"][0]]}
    with monkeypatch.context() as patch:
        patch.setattr(studio_assets, "_publish", missing)
        job = b.wait(b.approve(b.quote(one), one))
    assert job["state"] == "recoverable" and "staged" not in str(job)
    b.data("POST", b.runs + "/" + job["id"] + "/collect", 202)
    assert b.wait(job)["state"] == "complete" and len(calls) == 2
    assert len(b.recent()["assets"]) == 2

    # A result that never reached durable storage cannot be retrieved.
    with monkeypatch.context() as patch:
        patch.setattr(studio_runner, "_stage", missing)
        job = b.wait(b.approve(b.quote(one), one))
    assert job["state"] == "uncertain" and job["items"][0]["error"] == "trial_copy_failed"
    b.request("POST", b.runs + "/" + job["id"] + "/collect", 409)
    assert b.quote(one)["scope"]["previous_unknown"] and len(calls) == 3


def test_late_approval_remains_visible_and_expires_conservatively(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Bench(image_http_api, monkeypatch)
    spec = {**b.initial, "action": "edit", "model_id": b.model(), "variants": [{"prompt": "private"}]}
    offer = b.quote(spec)
    with Session(b.env["engine"]) as db:
        row = db.get(StudioShoot, offer["id"])
        assert row
        now = datetime.now(UTC)
        row.approval_id = key()
        row.state = "running"
        row.due_at = now + timedelta(minutes=1)
        row.receipt = {"approved_at": now.isoformat(), "items": [{"state": "copying", "submitted": True, "tokens": 123}]}
        row.created_at = now - timedelta(minutes=10)
        for i in range(32):
            stamp = now - timedelta(seconds=i + 1)
            db.add(
                StudioShoot(
                    tenant_id=row.tenant_id,
                    owner_id=row.owner_id,
                    project_id=row.project_id,
                    revision_id=row.revision_id,
                    model_id=row.model_id,
                    request_id=key(),
                    approval_id=key(),
                    fingerprint=row.fingerprint,
                    scope=row.scope,
                    state="failed",
                    expires_at=row.expires_at,
                    created_at=stamp,
                    receipt={"approved_at": stamp.isoformat(), "items": [{"state": "failed"}]},
                )
            )
        db.commit()
        items = b.recent()["items"]
        assert len(items) == 32 and items[0]["id"] == offer["id"] and items[0]["state"] == "running"
        row.due_at = now - timedelta(seconds=1)
        db.commit()
    expired = b.data("GET", b.runs + "/" + offer["id"])
    assert expired["state"] == expired["items"][0]["state"] == "uncertain"
    assert expired["items"][0]["tokens"] == 123
    again = b.quote(spec)
    assert again["scope"]["previous_unknown"] and b.approve(again, spec, 409)["detail"] == "check_previous"


def test_submitted_video_and_repeated_collection(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    """One submission, a failed poll, a failed transfer and a successful re-copy."""
    from collections.abc import AsyncIterator

    from api.media.studio_codec import ffmpeg
    from common import video_providers
    from common.video_protocol import VideoProgress, VideoSpec

    b = Bench(image_http_api, monkeypatch)
    model = b.model(video=True)
    spec = {
        **b.initial,
        "action": "motion",
        "model_id": model,
        "end": 50,
        "last_id": b.upload("blue"),
        "variants": [{"prompt": "private shot"}],
        "mode": "mask",
        "marks": [{"kind": "box", "points": [{"x": 2000, "y": 2000}, {"x": 8000, "y": 8000}]}],
    }
    movie = ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=4", "-an", "-c:v", "libx264", "-movflags", "frag_keyframe+empty_moov", "-f", "mp4", "pipe:1"])
    submits: list[VideoSpec] = []
    polls: list[str] = []

    async def stream() -> AsyncIterator[bytes]:
        if len(polls) == 2:
            raise TimeoutError("private download")
        yield movie

    class Client:
        async def submit(self, data: VideoSpec) -> VideoProgress:
            submits.append(data)
            assert data.seconds == 4 and data.first_frame and data.last_frame and not data.references and data.resolution == "480p"
            return VideoProgress("vendor-key", "queued")

        async def poll(self, op: str) -> VideoProgress:
            assert op == "vendor-key"
            polls.append(op)
            if len(polls) == 1:
                raise TimeoutError("private failure")
            return VideoProgress(op, "succeeded", stream=stream, total_tokens=38430)

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(video_providers, "get_client", lambda _: Client())
    offer = b.quote(spec)
    assert offer["scope"]["cost"]["amount_micros"] == 38430 * 46
    assert b.approve(offer, spec, 409, budget_micros=1)["detail"] == "budget_changed"
    receipt = b.wait(b.approve(offer, spec))
    url = b.runs + "/" + receipt["id"] + "/collect"
    for _ in range(2):
        assert receipt["state"] == "recoverable" and "vendor-key" not in str(receipt) and "private" not in str(receipt), receipt
        b.request("POST", url, 404, actor="other")
        receipt = b.wait(b.data("POST", url, 202))
    assert receipt["state"] == "complete", receipt
    assert len(submits) == 1 and len(polls) == 3
    (item,) = receipt["items"]
    assert item["cost_micros"] == 38430 * 46 and item["currency"] == "CNY"
    assert {a["id"]: a["properties"]["frames"] for a in b.recent()["assets"]} == {item["raw_id"]: 96, item["asset_id"]: 30}
    assert b.data("GET", b.path)["revision"] == b.rev
    b.request("POST", url, 409)
    with Session(b.env["engine"]) as db:
        registered = db.get(TenantModel, model)
        assert registered and registered.used_tokens == 38430


def test_parallel_approval_and_revocation_between_calls(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    b = Bench(image_http_api, monkeypatch)
    model = b.model()
    spec = {**b.initial, "action": "edit", "model_id": model, "variants": [{"prompt": "one"}, {"prompt": "two"}]}
    offer = b.quote(spec)
    approval_key = key()
    calls = []
    barrier = Barrier(2)

    async def revoke(*args: Any) -> ImageResult:
        calls.append(1)
        get_app_config().creative_studio.trial_models.pop(model)
        return ImageResult([GeneratedImage(picture("blue"), "image/png")])

    def send() -> Json:
        barrier.wait(8)
        return b.approve(offer, spec, request=approval_key)

    monkeypatch.setattr(studio_adapters, "edit", revoke)
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(send) for _ in range(2)]
        assert {a.result()["id"] for a in attempts} == {offer["id"]}
    result = b.wait(offer)
    assert result["state"] == "partial" and result["items"][1]["error"] == "route_unavailable", result
    assert len(calls) == 1 and len(b.recent()["assets"]) == 1
