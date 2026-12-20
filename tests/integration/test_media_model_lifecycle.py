"""Keep registered models available while private media operations need them."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import ImageBatch, TenantModel, VideoJob
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.registered_model import register_model

pytestmark = pytest.mark.integration


def test_image_registration_waits_for_pending_delivery_and_preserves_history(http: tuple[Any, ...]) -> None:
    client, tenant, engine, _ = http
    name = "flux-3.1-image"
    actor, request_id, batch_id = (uuid4().hex for _ in range(3))
    now = datetime.now(UTC)
    with Session(engine) as db:
        model = register_model(db, tenant_id=tenant, provider_name="BFL", model_name=name, model_types=("image_generation",))
        model_id = model.id
        db.add(
            ImageBatch(
                id=batch_id,
                tenant_id=tenant,
                owner_id=actor,
                request_id=request_id,
                fingerprint="a" * 64,
                created_at=now,
                state="running",
                next_poll_at=now + timedelta(seconds=5),
                upstream_id="private-image-operation",
                model_id=model_id,
                model_name=name,
                provider="BFL",
                source="studio",
                prompt="private image",
                params={},
                input_ids=[],
                images=[],
            )
        )
        db.commit()

    url = "/api/v1/providers/BFL/instances/fixture/models"
    blocked = client.request("DELETE", url, json={"model_name": [name]})
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["data"]["references"] == [{"resource_type": "ImageBatch", "resource_name": None, "resource_id": None, "is_deleted": False, "model_names": [name]}]
    assert all(value not in blocked.text for value in (request_id, batch_id, actor, "private image", "private-image-operation"))
    with Session(engine) as db:
        assert db.get(TenantModel, model_id) is not None
        batch = db.get_one(ImageBatch, batch_id)
        # A crash after dispatch must not block deletion forever.
        batch.created_at = now - timedelta(hours=1)
        db.commit()
    assert client.request("DELETE", url, json={"model_name": [name]}).status_code == 200
    with Session(engine) as db:
        assert db.get(TenantModel, model_id) is None
        assert db.get_one(ImageBatch, batch_id).request_id == request_id


@pytest.mark.parametrize("scope", ["platform", "gateway"])
def test_video_delivery_blocks_provider_deletion_but_pending_cleanup_does_not(http: tuple[Any, ...], scope: str) -> None:
    client, tenant, engine, _ = http
    name = "doubao-seedance-2-5-260628"
    now = datetime.now(UTC)
    actor = uuid4().hex
    with Session(engine) as db:
        model = register_model(db, tenant_id=tenant, provider_name="VolcEngine", model_name=name, model_types=("video_generation",))
        model_id = model.id
        for state in ("queued", "copy_failed"):
            db.add(
                VideoJob(
                    id=uuid4().hex,
                    tenant_id=tenant,
                    scope=scope,
                    owner_id=actor,
                    request_id=uuid4().hex,
                    fingerprint="a" * 64,
                    created_at=now,
                    updated_at=now,
                    state=state,
                    key_name="private gateway key" if scope == "gateway" else None,
                    prompt="private clip" if scope == "platform" else None,
                    model_id=model_id,
                    model_name=name,
                    provider="VolcEngine",
                    call_name=name,
                    seconds=5,
                    size="1280x720",
                    next_poll_at=now + timedelta(minutes=2),
                )
            )
        db.commit()
    path = "/api/v1/providers/VolcEngine"
    blocked = client.delete(path)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["data"]["references"] == [{"resource_type": "VideoJob", "resource_name": None, "resource_id": None, "is_deleted": False, "model_names": [name]}]
    with Session(engine) as db:
        assert db.get(TenantModel, model_id) is not None
        jobs = db.scalars(select(VideoJob).where(VideoJob.owner_id == actor)).all()
        assert len(jobs) == 2
        for job in jobs:
            assert all(field not in blocked.text for field in (job.id, actor, job.request_id, "private gateway key", "private clip"))
            if job.state == "copy_failed":
                job.state = "removed"
                job.storage_id = uuid4().hex
                job.content_size = 456
            else:
                job.state = "cancelled"
                job.next_poll_at = None
        db.commit()
    assert client.delete(path).status_code == 200
    with Session(engine) as db:
        assert db.get(TenantModel, model_id) is None
        assert set(db.scalars(select(VideoJob.state).where(VideoJob.owner_id == actor))) == {"removed", "cancelled"}


def test_kling_key_registers_media_only_and_rejects_foreign_endpoints(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.db_models import TenantModelInstance
    from common import settings
    from common.app_config import get_factory_llm_infos

    client, _, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    prefix = "/api/v1/providers/Kling/instances"
    candidate = {"api_key": "synthetic-credential", "instance_name": "beijing", "base_url": "https://api-beijing.klingai.com"}
    assert client.post(prefix, json={**candidate, "base_url": "https://example.invalid"}).status_code == 400
    with Session(engine) as db:
        assert db.scalar(select(TenantModelInstance.id)) is None
    created = client.post(prefix, json=candidate)
    assert created.status_code == 200, created.text
    inventory = client.get("/api/v1/models")
    models = {row["name"]: row for row in inventory.json()["data"]["items"]}
    assert {name: row["model_types"] for name, row in models.items()} == {
        "kling-4.5-preview": ["video_generation"],
        "kling-4.0": ["video_generation"],
        "kling-4.0-flash": ["video_generation"],
        "kling-image-4.0": ["image_generation"],
    }
    spec = models["kling-image-4.0"]["image_generation"]
    assert spec["max_references"] == 10 and spec["reference_limits"]["max_ratio"] == 2.5
    assert spec["parameters"]["resolution"]["enum"] == ["2k", "4k", "8k"]
    assert all(candidate["api_key"] not in result.text for result in (created, inventory, client.get(prefix)))
    assert client.put(prefix + "/beijing", json={"base_url": "https://example.invalid"}).status_code == 400
    assert client.put(prefix + "/beijing/models", json={"model_name": ["kling-image-4.0"], "model_type": ["chat"]}).status_code == 400
    with Session(engine) as db:
        saved = db.scalars(select(TenantModelInstance)).one()
        assert saved.base_url == candidate["base_url"] and saved.api_key == candidate["api_key"]
        assert {row.model_name: row.model_types for row in db.scalars(select(TenantModel))} == {name: item["model_types"] for name, item in models.items()}
