"""Restart, concurrent polls, storage failure, and deletion for accepted FLUX image jobs."""

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
import requests
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session

from api.db import db_models
from api.db.db_models import Conversation, Dialog, ImageBatch, PlatformImageUsage, TenantModel, TenantModelInstance, TenantModelProvider
from api.db.model_contract import MODEL_TYPE_BITS
from api.db.services import image_generation_service as service
from api.db.services.file_service import FileService
from api.db.services.image_request import GenerationRequest
from tests.support.database import _alembic_config
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import _image
from tests.support.document_image_read_service import image_resources as image_resources
from tests.support.event_loop import run

pytestmark = pytest.mark.integration


def test_polling_upgrade_preserves_existing_batches(bootstrapped_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    revision = ScriptDirectory.from_config(_alembic_config()).get_revision("e51217aa64bf")
    assert revision is not None and revision.down_revision == "cc310d5ab54e"
    migration = revision.module
    schema = "flux_" + uuid4().hex
    with bootstrapped_engine.begin() as connection:
        connection.execute(sa.schema.CreateSchema(schema))
        monkeypatch.setattr(migration, "_SCHEMA", schema)
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        table = sa.Table("t_ai_image_batches", sa.MetaData(schema=schema), sa.Column("id", sa.String(32), primary_key=True))
        table.create(connection)
        connection.execute(table.insert().values(id="original"))
        migration.upgrade()
        migration.upgrade()
        migrated = sa.Table(table.name, sa.MetaData(schema=schema), autoload_with=connection)
        assert connection.execute(sa.select(migrated)).one() == ("original", None, None)
        assert {index.name for index in migrated.indexes} == {"ix_image_batch_poll"}
        migration.downgrade()
        assert [col["name"] for col in sa.inspect(connection).get_columns(table.name, schema=schema)] == ["id"]
        table.drop(connection)
        connection.execute(sa.schema.DropSchema(schema))


def test_recover_without_repeating_paid_posts(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = image_http_api
    sessions = async_sessionmaker(env["async_engine"], expire_on_commit=False)
    monkeypatch.setattr(db_models, "async_session_factory", sessions)
    owner = env["ids"]["owner"]
    provider, instance, model, chat, session = (uuid4().hex for _ in range(5))
    with Session(env["engine"]) as db:
        db.add(TenantModelProvider(id=provider, tenant_id=owner, provider_name="BFL"))
        db.flush()
        db.add(TenantModelInstance(id=instance, provider_id=provider, instance_name="test", api_key="test-only-secret"))
        db.flush()
        db.add(TenantModel(id=model, provider_id=provider, instance_id=instance, model_name="flux-3.1-image", model_type=MODEL_TYPE_BITS["image_generation"]))
        db.add(Dialog(id=chat, tenant_id=owner, llm_id="", name="private"))
        db.add(Conversation(id=session, dialog_id=chat, user_id=owner, message=[], reference=[]))
        db.commit()

    submitted: list[str] = []
    polls: list[str] = []
    downloads: list[str] = []

    def vendor(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            prompt = json.loads(request.content)["prompt"]
            submitted.append(prompt)
            if prompt == "lost":
                raise httpx.ReadTimeout("test-only-secret")
            job = f"private-{prompt}"
            return httpx.Response(200, json={"polling_url": f"https://api.eu2.bfl.ai/v1/get_result?id={job}&token=not-persisted", "id": job})
        if request.url.host == "api.eu2.bfl.ai":
            job = request.url.params["id"]
            assert request.headers["x-key"] == "test-only-secret" and "token" not in request.url.params
            polls.append(job)
            if job in ("private-blocked", "private-error"):
                return httpx.Response(200, json={"id": job, "status": "Error" if job == "private-error" else "Content Moderated"})
            if job == "private-first" and polls.count(job) == 1:
                return httpx.Response(200, json={"id": job, "status": "Pending"})
            return httpx.Response(200, json={"id": job, "status": "Ready", "cost": 1.5, "result": {"sample": f"https://delivery-eu2.bfl.ai/{job}.png?sig=private-download-{len(polls)}"}})
        assert "x-key" not in request.headers
        downloads.append(str(request.url))
        if len(downloads) == 1 or request.url.path == "/private-undelivered.png":
            return httpx.Response(403)
        return httpx.Response(200, content=_image("PNG"))

    monkeypatch.setattr(service, "_flux_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(vendor)))

    def http(method: str, path: str = "", actor: str = "owner", **kwargs: Any) -> requests.Response:
        url = path if path.startswith("/api/") else "/api/v1/image-generations" + path
        response = requests.request(method, env["base"] + url, headers={"Authorization": "Bearer " + env["tokens"][actor]}, timeout=30, **kwargs)
        assert all(word not in response.content for word in (b"test-only-secret", b"api.eu2", b"private-", b"next_poll_at", b"upstream_id"))
        return response

    def submit(body: dict[str, Any]) -> str:
        response = http("POST", json=body)
        assert response.status_code == 202, response.text
        batch_id = str(response.json()["data"]["id"])
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with Session(env["engine"]) as db:
                row = db.get(ImageBatch, batch_id)
                assert row
                if row.upstream_id or row.state not in ("queued", "running"):
                    return batch_id
            time.sleep(0.05)
        raise AssertionError("Submission did not settle")

    def due(batch_id: str) -> None:
        with Session(env["engine"]) as db:
            row = db.get(ImageBatch, batch_id)
            assert row and row.state in ("queued", "running")
            row.next_poll_at = datetime.now(UTC) - timedelta(seconds=1)
            db.commit()

    async def race() -> None:
        await asyncio.gather(service.poll_due_flux(), service.poll_due_flux())

    original = service.store_runtime_image
    writes: list[str] = []

    def store(owner_id: str, data: bytes, mime: str, name: str, origin: dict[str, Any] | None) -> dict[str, Any]:
        assert origin is None
        if not writes:
            writes.append("failed")
            raise OSError("downstream unavailable")
        result = original(owner_id, data, mime, name, origin)
        writes.append(result["id"])
        return result

    monkeypatch.setattr(service, "store_runtime_image", store)

    body = {"model_id": model, "request_id": uuid4().hex, "prompt": "first", "chat_id": chat, "session_id": session, "source": "chat"}
    batch = submit(body)
    assert submit(body) == batch and submitted == ["first"]
    assert http("GET", "/" + batch, "other").status_code == 404
    assert http("DELETE", "/" + batch).status_code == 409
    with Session(env["engine"]) as db:
        row = db.get(ImageBatch, batch)
        assert row and row.upstream_id == "api.eu2.bfl.ai:private-first" and row.next_poll_at
    # Simulate a crash between acquiring a lease and polling, then recover in a distinct worker.
    abandoned = run(service._lease_flux(batch))
    assert abandoned
    run(race())
    assert polls == []
    due(batch)
    run(race())
    assert polls == ["private-first"] and not downloads
    run(service._failed(batch, "refused", abandoned.next_poll_at))
    for count in (1, 2, 3):
        due(batch)
        run(race())
        assert len(downloads) == count and len(set(downloads)) == count
        if count < 3:
            assert http("GET", "/" + batch).json()["data"]["state"] == "running"
    assert submitted == ["first"] and len(polls) == 4
    ready = http("GET", "/" + batch).json()["data"]
    assert ready["state"] == "succeeded" and len(ready["images"]) == 1
    assert http("GET", ready["images"][0]["url"]).content == _image("PNG")
    assert http("GET", ready["images"][0]["url"], "other").status_code == 404
    with Session(env["engine"]) as db:
        row = db.get(ImageBatch, batch)
        assert row and row.upstream_id is None and row.next_poll_at is None
        conversation = db.get(Conversation, session)
        assert conversation and len(conversation.message or []) == 2
        usage = db.scalars(sa.select(PlatformImageUsage).where(PlatformImageUsage.run_id == batch)).one()
        assert usage.id == batch and usage.source == "chat" and usage.actor_id == owner and usage.generated_images == 1
        assert usage.cost_usd == Decimal("0.015") and usage.price_source == "bfl_credits"

    # A lost POST may have been accepted. Neither replay nor background recovery buys another image.
    lost = {**body, "prompt": "lost", "request_id": uuid4().hex}
    uncertain = submit(lost)
    assert submit(lost) == uncertain
    run(race())
    assert http("GET", "/" + uncertain).json()["data"]["state"] == "unknown"
    assert submitted == ["first", "lost"]
    with Session(env["engine"]) as db:
        lost_usage = db.get(PlatformImageUsage, uncertain)
        assert lost_usage and lost_usage.outcome == "unknown" and lost_usage.cost_usd is None

    async def reserved(prompt: str) -> str:
        async with sessions() as db:
            row, created = await service.Gallery(owner, owner).reserve(db, GenerationRequest(request_id=uuid4().hex, model_id=model, prompt=prompt))
            assert created
            return row.id

    interrupted = run(reserved("interrupted"))
    assert run(service._claim(interrupted))
    due(interrupted)
    run(race())
    assert http("GET", "/" + interrupted).json()["data"]["state"] == "unknown" and "interrupted" not in submitted

    unsent = run(reserved("unsent"))
    due(unsent)
    run(race())
    assert submitted == ["first", "lost", "unsent"]
    due(unsent)
    run(race())
    assert http("GET", "/" + unsent).json()["data"]["state"] == "succeeded"

    for prompt, reason in (("blocked", "refused"), ("error", "provider_error")):
        failed = submit({**body, "prompt": prompt, "request_id": uuid4().hex})
        due(failed)
        run(race())
        run(service.poll_due_flux())
        response = http("GET", "/" + failed).json()["data"]
        assert response["state"] == "failed" and response["error_code"] == reason
        assert submitted.count(prompt) == 1 and polls.count("private-" + prompt) == 1
        with Session(env["engine"]) as db:
            failed_usage = db.get(PlatformImageUsage, failed)
            assert failed_usage and failed_usage.outcome == ("refused" if prompt == "blocked" else "failed")

    # A vendor-settled generation must be counted even when no download ever succeeds.
    undelivered = submit({**body, "prompt": "undelivered", "request_id": uuid4().hex})
    for _ in range(2):
        due(undelivered)
        run(race())
        with Session(env["engine"]) as db:
            settled = db.scalars(sa.select(PlatformImageUsage).where(PlatformImageUsage.run_id == undelivered)).one()
            assert settled.outcome == "success" and settled.generated_images == 1 and settled.cost_usd == Decimal("0.015")
            assert settled.price_source == "bfl_credits" and settled.usage_details["credits"] == 1.5
    with Session(env["engine"]) as db:
        row = db.get(ImageBatch, undelivered)
        assert row and row.state == "running" and not row.images
        row.created_at = datetime.now(UTC) - timedelta(hours=1)
        db.commit()
    due(undelivered)
    run(service.poll_due_flux())
    expired = http("GET", "/" + undelivered).json()["data"]
    assert expired["state"] == "failed" and expired["error_code"] == "delivery_failed"
    with Session(env["engine"]) as db:
        settled = db.scalars(sa.select(PlatformImageUsage).where(PlatformImageUsage.run_id == undelivered)).one()
        assert settled.outcome == "success" and settled.cost_usd == Decimal("0.015")
    assert submitted.count("undelivered") == 1 and polls.count("private-undelivered") == 2

    # Never trust an operation identifier restored from SQL. No API key may leave the configured provider.
    tampered = submit({**body, "prompt": "tampered", "request_id": uuid4().hex})
    with Session(env["engine"]) as db:
        row = db.get(ImageBatch, tampered)
        assert row
        row.upstream_id = "evil.example:private-tampered"
        db.commit()
    before = (len(downloads), len(polls))
    due(tampered)
    run(race())
    assert (len(downloads), len(polls)) == before
    with Session(env["engine"]) as db:
        row = db.get(ImageBatch, tampered)
        assert row
        row.created_at = datetime.now(UTC) - timedelta(hours=1)
        db.commit()
    due(tampered)
    run(service.poll_due_flux())
    assert http("GET", "/" + tampered).json()["data"]["state"] == "unknown"

    # Delete the chat after storing a result but before publication. The late writer must remove both objects.
    deleting = submit({**body, "prompt": "delete", "request_id": uuid4().hex})
    publish = service._publish

    async def delete_before_publish(row: ImageBatch, images: list[dict[str, Any]]) -> bool:
        response = await asyncio.to_thread(http, "DELETE", f"/api/v1/chats/{chat}/sessions", json={"ids": [session]})
        assert response.status_code == 200 and response.json()["code"] == 0
        return await publish(row, images)

    monkeypatch.setattr(service, "_publish", delete_before_publish)
    due(deleting)
    run(service.poll_due_flux())
    assert http("GET", "/" + deleting).status_code == 404
    with Session(env["engine"]) as db:
        row = db.get(ImageBatch, deleting)
        assert row and row.state == "removed" and row.upstream_id is None and row.next_poll_at is None
        assert db.get(Conversation, session) is None
    assert len(writes) == 4
    for file_id in [writes[1], writes[-1]]:
        for key in (file_id, FileService._runtime_descriptor_key(file_id)):
            assert env["storage"].get_bytes(f"{owner}-downloads", key) is None
