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
from api.db.services import studio_adapters, studio_assets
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
