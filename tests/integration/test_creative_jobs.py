"""Exercise HTTP, private buckets, async leases and real FFmpeg. The provider alone is stubbed."""

import json
import shutil
import time
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Event
from typing import Any
from zipfile import ZipFile

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session

from api.db.db_models import StudioJob, TenantModel, TenantModelInstance, TenantModelProvider
from api.db.model_contract import MODEL_TYPE_BITS
from api.db.services import studio_jobs, studio_planner, tenant_llm_service
from api.media.studio_protocol import StudioError
from tests.integration.test_creative_assets import picture
from tests.support.creative_studio import Workbench, key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration
Json = dict[str, Any]


def registered(s: Workbench, patch: pytest.MonkeyPatch) -> str:
    provider, instance, model = key(), key(), key()
    patch.setattr(tenant_llm_service, "async_session_factory", async_sessionmaker(s.env["async_engine"], expire_on_commit=False))
    with Session(s.env["engine"]) as db:
        db.add(TenantModelProvider(id=provider, tenant_id=s.env["ids"]["owner"], provider_name="OpenAI"))
        db.flush()
        db.add(TenantModelInstance(id=instance, provider_id=provider, instance_name="test", api_key="test-only-secret", base_url="https://example.invalid/v1"))
        db.flush()
        db.add(TenantModel(id=model, provider_id=provider, instance_id=instance, model_name="gpt-5.4-mini", model_type=MODEL_TYPE_BITS["chat"]))
        db.commit()
    return model


def wait(s: Workbench, path: str) -> Json:
    for _ in range(100):
        job = s.data("GET", path)
        if job["state"] not in ["queued", "running"]:
            return job
        time.sleep(0.1)
    pytest.fail("no receipt")


def test_bounded_plan(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Workbench(image_http_api, monkeypatch)
    path = s.start()
    rev = s.data("GET", path)["revision"]
    model = registered(s, monkeypatch)
    assert s.data("GET", "/creative/planners")["items"][0]["id"] == model
    calls = []
    body = {"model_id": model, "revision_id": rev["id"], "assets": [], "goal": "private brief", "language": "en", "confirm_one_call": True}
    headers = {"Idempotency-Key": key()}

    async def invoke(config: Json, context: Json) -> tuple[str, Json]:
        calls.append(config["id"])
        assert context["brief"] == "private brief" and "revision_id" not in context
        card = {"title": "Dusk", "note": "Wide angle", "seconds": 3, "source": 0, "scene": "Sky"}
        if len(calls) == 2:
            card["tools"] = "no"
        if len(calls) == 3:
            raise StudioError("dispatch_unknown", 502)
        return json.dumps({"items": [card]}), {"input": 51, "output": 50, "tokens": 101}

    monkeypatch.setattr(studio_planner, "invoke", invoke)
    s.request("POST", path + "/plans", 422, headers=headers, json={**body, "confirm_one_call": False})
    s.request("POST", path + "/plans", 404, headers=headers, json={**body, "model_id": key()})
    s.request("POST", path + "/plans", 404, headers=headers, json={**body, "assets": [key()]})
    item = s.data("POST", path + "/plans", 202, headers=headers, json=body)
    jobs = path + "/jobs/"
    receipt = jobs + item["id"]
    s.request("GET", receipt, 404, actor="other")
    result = wait(s, receipt)
    assert result["state"] == "complete" and result["items"][0]["frames"] == 72 and result["tokens"] == 101
    assert s.data("POST", path + "/plans", 202, headers=headers, json=body) == result
    s.request("POST", path + "/plans", 409, headers=headers, json={**body, "goal": "unrelated"})
    assert s.data("GET", path)["revision"] == rev
    assert calls == [model]
    with Session(s.env["engine"]) as db:
        row = db.get(StudioJob, item["id"])
        assert row and "private" not in str(row.payload) and "test-only-secret" not in str(row.payload)
        registered_model = db.get(TenantModel, model)
        assert registered_model and registered_model.used_tokens == 101
    for outcome in ["failed", "interrupted"]:
        other = s.data("POST", path + "/plans", 202, headers={"Idempotency-Key": key()}, json=body)
        detail = jobs + other["id"]
        assert wait(s, detail)["state"] == outcome
        s.request("POST", detail + "/resume", 409)
    assert len(calls) == 3
    rev["document"]["format"] = "square"
    s.save(path, rev)
    s.request("POST", path + "/plans", 412, headers={"Idempotency-Key": key()}, json=body)
    assert len(calls) == 3


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="no media capability")
def test_export_is_pinned(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Workbench(image_http_api, monkeypatch)
    path = s.start()
    rev = s.data("GET", path)["revision"]
    s.request("POST", path + "/exports", 422, json={"kind": "package", "revision_id": rev["id"]}, headers={"Idempotency-Key": key()})
    image = s.data("POST", path + "/uploads", 201, files={"file": ("x.png", picture("blue"))}, headers={"Idempotency-Key": key()})
    shot, take = key(), key()
    rev["document"].update(shots=[{"id": shot, "title": "A", "takes": [{"id": take, "asset_id": image["id"]}]}], clips=[{"id": key(), "shot_id": shot, "take_id": take, "frames": 18}])
    base = s.save(path, rev)
    body = {"kind": "package", "revision_id": base["id"]}
    headers = {"Idempotency-Key": key()}
    original = studio_jobs.deliver
    started, release = Event(), Event()

    def pause(*args: Any, **kwargs: Any) -> Any:
        started.set()
        assert release.wait(15)
        return original(*args, **kwargs)

    monkeypatch.setattr(studio_jobs, "deliver", pause)
    try:
        item = s.data("POST", path + "/exports", 202, headers=headers, json=body)
        assert started.wait(5)
        s.request("POST", path + "/exports", 409, headers={"Idempotency-Key": key()}, json=body)
        base["document"]["clips"][0]["frames"] = 30
        s.save(path, base, "v3")
    finally:
        release.set()
    receipt = path + "/jobs/" + item["id"]
    done = wait(s, receipt)
    assert done["state"] == "complete", done
    assert s.data("POST", path + "/exports", 202, headers=headers, json=body) == done
    assert len(s.data("GET", path + "/jobs?branch_id=" + base["branch_id"])["items"]) == 1
    s.request("GET", receipt + "/content", 404, actor="other")
    data = s.request("GET", receipt + "/content")
    assert len(data.content) == done["bytes"] and "key" not in done
    with ZipFile(BytesIO(data.content)) as bundle:
        assert json.loads(bundle.read("manifest.json"))["frames"] == 18

    async def stopped(*args: Any) -> None:
        pass

    monkeypatch.setattr(studio_jobs, "run", stopped)
    req = {**body, "kind": "review"}
    queued = s.data("POST", path + "/exports", 202, json=req, headers={"Idempotency-Key": key()})
    href = path + "/jobs/" + queued["id"]
    with Session(s.env["engine"]) as db:
        stale = db.get(StudioJob, queued["id"])
        assert stale
        stale.due_at = datetime.now(UTC) - timedelta(minutes=1)
        db.commit()
    assert s.data("GET", href)["state"] == "interrupted"
    assert s.data("POST", href + "/resume", 202)["state"] == "queued"
    assert s.data("POST", href + "/cancel")["state"] == "cancelled"
    assert s.data("POST", href + "/resume", 202)["state"] == "cancelled"
