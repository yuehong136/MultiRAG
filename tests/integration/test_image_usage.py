"""Real PostgreSQL persistence, idempotency, grouped counts and tenant boundaries."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from api.db import db_models
from api.db.db_models import GatewayModelSetting, PlatformImageUsage, UserCanvas, UserTenant
from api.db.services.image_usage_service import ImageUsageContext, ImageUsageDenied, image_usage_summary, record_image_usage
from api.db.services.llm_service import LLMBundle
from api.model_gateway import pricing
from core.llm.image_generation import GeneratedImage, ImageResult, InputImage
from tests.support.database import _alembic_config

pytestmark = pytest.mark.integration


def test_image_usage_revision_is_repeatable(bootstrapped_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    rev = ScriptDirectory.from_config(_alembic_config()).get_revision("c8e79f41b650")
    assert rev is not None and rev.down_revision == "c7e9b1d3f5a7"
    migration = rev.module
    schema = "images_" + uuid4().hex
    with bootstrapped_engine.begin() as connection:
        connection.execute(sa.schema.CreateSchema(schema))
        monkeypatch.setattr(migration, "SCHEMA", schema)
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        migration.upgrade()
        table = PlatformImageUsage.__table__
        inspector = sa.inspect(connection)

        def definition(namespace: str) -> dict[str, Any]:
            return {col["name"]: (str(col["type"]), col["nullable"]) for col in inspector.get_columns(table.name, schema=namespace)}

        assert definition(schema) == definition("usr_ai")
        assert {tuple(index["column_names"]) for index in inspector.get_indexes(table.name, schema=schema)} == {
            ("tenant_id", "started_at"),
            ("tenant_id", "actor_id", "started_at"),
        }
        migration.downgrade()
        assert not sa.inspect(connection).has_table(table.name, schema=schema)
        connection.execute(sa.schema.DropSchema(schema))


async def test_platform_image_usage_isolation_and_cost(bootstrapped_async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = async_sessionmaker(bootstrapped_async_engine, expire_on_commit=False)
    monkeypatch.setattr(db_models, "async_session_factory", sessions)
    monkeypatch.setattr(
        pricing,
        "_installed",
        pricing.PriceTable(
            {
                "volcengine/image-test": {
                    "litellm_provider": "volcengine",
                    "output_cost_per_image": 0.01,
                    "output_cost_per_image_2K": 0.05,
                    "input_cost_per_image": 0.02,
                }
            }
        ),
    )
    tenant, other, owner, member, admin, agent, model = [uuid4().hex for _ in range(7)]
    now = datetime(2026, 12, 17, 12, tzinfo=UTC)
    midnight = now.replace(hour=0)
    sample = GeneratedImage(b"private", "image/png", {"size": "2048x2048", "text": "private"})
    result = ImageResult([sample, sample], {"generated_images": 2, "metadata": "private"})
    async with sessions.begin() as db:
        for actor, role in [(member, "normal"), (owner, "owner"), (admin, "admin")]:
            db.add(UserTenant(id=uuid4().hex, user_id=actor, tenant_id=tenant, role=role, invited_by=owner))
        db.add(UserCanvas(id=agent, user_id=tenant, title="A drawing assistant"))
        db.add(GatewayModelSetting(id=uuid4().hex, tenant_id=tenant, model_id=model, input_cost_per_token=Decimal("0.001"), output_cost_per_token=Decimal("0.002"), created_by=owner))

    async def save(
        actor: str | None,
        *,
        tenant_id: str = tenant,
        attempt: str | None = None,
        started: datetime = midnight,
        image: ImageResult | None = result,
        name: str = "image-test",
        model_id: str | None = None,
    ) -> None:
        await record_image_usage(
            attempt_id=attempt or uuid4().hex,
            tenant_id=tenant_id,
            model_id=model_id,
            provider="VolcEngine",
            model_name=name,
            context=ImageUsageContext(actor, "agent", agent_id=agent, run_id="run", tool_call_id="tool"),
            operation="edit",
            input_images=1,
            outcome="success" if image else "failed",
            result=image,
            started_at=started,
            duration_ms=50,
        )

    duplicate = uuid4().hex
    await save(member, attempt=duplicate)
    await save(member, attempt=duplicate)
    await save(member, tenant_id=other, name="foreign")
    await save(member, started=midnight - timedelta(microseconds=1))
    await save(member, started=now)
    await save(owner, name="unknown")
    await save(owner, name="custom", model_id=model, image=ImageResult([sample], {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8}))
    await save(None, image=None)
    async with sessions() as reader:
        row = await reader.get(PlatformImageUsage, duplicate)
        assert row is not None and row.generated_images == 2 and row.total_tokens is None
        assert row.cost_usd == Decimal("0.12") and row.price_source == "litellm"
        assert "private" not in str(row.usage_details)
        mine = await image_usage_summary(reader, tenant_id=tenant, actor_id=member, days=1, scope="mine", now=now)
        assert not mine["can_view_tenant"]
        assert mine["totals"] == {"requests": 1, "successful": 1, "generated_images": 2, "unknown_costs": 0, "cost_usd": 0.12}
        assert mine["items"][0]["agent_name"] == "A drawing assistant"
        with pytest.raises(ImageUsageDenied):
            await image_usage_summary(reader, tenant_id=tenant, actor_id=member, days=1, scope="tenant", now=now)
        with pytest.raises(ImageUsageDenied):
            await image_usage_summary(reader, tenant_id=other, actor_id=owner, days=1, scope="mine", now=now)
        for actor in (admin, owner):
            all_images = await image_usage_summary(reader, tenant_id=tenant, actor_id=actor, days=1, scope="tenant", now=now)
            assert all_images["can_view_tenant"]
            assert all_images["groups"] == 3 and "foreign" not in str(all_images) and member not in str(all_images)
            assert all_images["totals"] == {"requests": 4, "successful": 3, "generated_images": 5, "unknown_costs": 2, "cost_usd": 0.133}
            assert next(item for item in all_images["items"] if item["model_name"] == "unknown")["cost_usd"] is None
        empty = await image_usage_summary(reader, tenant_id=tenant, actor_id=admin, days=1, scope="mine", now=now)
        assert empty["items"] == [] and empty["totals"]["requests"] == 0 and empty["totals"]["cost_usd"] is None
    # Remove only rows reserved by this test before another module uses the session-scoped scratch database.
    async with sessions.begin() as db:
        await db.execute(sa.delete(PlatformImageUsage).where(PlatformImageUsage.tenant_id.in_([tenant, other])))
        await db.execute(sa.delete(UserTenant).where(UserTenant.tenant_id == tenant))
        await db.execute(sa.delete(GatewayModelSetting).where(GatewayModelSetting.tenant_id == tenant))
        await db.execute(sa.delete(UserCanvas).where(UserCanvas.id == agent))


async def test_native_generation_and_edits_preserve_price_sources(bootstrapped_async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = async_sessionmaker(bootstrapped_async_engine, expire_on_commit=False)
    monkeypatch.setattr(db_models, "async_session_factory", sessions)
    tenant, custom = uuid4().hex, uuid4().hex
    async with sessions.begin() as db:
        db.add(GatewayModelSetting(id=uuid4().hex, tenant_id=tenant, model_id=custom, input_cost_per_token=Decimal("0.001"), output_cost_per_token=Decimal("0.002"), created_by=tenant))

    gemini = {"input_tokens": 10, "output_tokens": 25, "output_tokens_details": {"reasoning_tokens": 5, "image_tokens": 20}}
    wan = {"generated_images": 2, "image_count": 2, "cost": 999}
    cases = [
        ("BFL", "flux-3.1-image", "", {"cost": 1.5}, "bfl_credits", Decimal("0.015")),
        ("BFL", "flux-3.1-image", "", {}, None, None),
        ("Gemini", "gemini-nano-banana-3", "", gemini, "gemini_standard", Decimal("0.0006525")),
        ("Gemini", "gemini-nano-banana-3", "", gemini, "custom", Decimal("0.06")),
        ("Tongyi-Qianwen", "wan2.7-image-pro", "https://dashscope-intl.aliyuncs.com/api/v1", wan, "wan_sg", Decimal("0.15")),
        ("Tongyi-Qianwen", "wan2.7-image-pro", "https://dashscope.aliyuncs.com", wan, None, None),
    ]
    try:
        for provider, model, url, usage, source, expected in cases:
            bundle = object.__new__(LLMBundle)
            bundle.db = None
            bundle.tenant_id = tenant
            bundle.model_config = {"id": custom if source == "custom" else uuid4().hex, "llm_factory": provider, "api_base": url}
            bundle.llm_name = model
            bundle.langfuse = None
            result = ImageResult([GeneratedImage(b"private", "image/png")], {**usage, "private": "private"})
            bundle.mdl = MagicMock(async_generate=AsyncMock(return_value=result))
            monkeypatch.setattr(bundle, "_record_usage_async", AsyncMock(return_value=True))
            for refs in ([], [InputImage(b"private", "image/png")]):
                await bundle.async_generate_image("private", refs)
            async with sessions() as reader:
                rows = (await reader.scalars(sa.select(PlatformImageUsage).where(PlatformImageUsage.tenant_id == tenant, PlatformImageUsage.model_id == bundle.model_config["id"]))).all()
                assert len(rows) == 2 and {row.operation for row in rows} == {"generate", "edit"}
                for row in rows:
                    assert (row.price_source, row.cost_usd) == (source, expected)
                    assert "private" not in repr(row.usage_details) and "aliyuncs" not in repr(row.usage_details)
                    if source == "bfl_credits":
                        assert row.usage_details["credits"] == 1.5
    finally:
        async with sessions.begin() as db:
            await db.execute(sa.delete(PlatformImageUsage).where(PlatformImageUsage.tenant_id == tenant))
            await db.execute(sa.delete(GatewayModelSetting).where(GatewayModelSetting.tenant_id == tenant))


async def test_bundle_records_direct_calls_even_without_tokens_or_price(bootstrapped_async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = async_sessionmaker(bootstrapped_async_engine, expire_on_commit=False)
    monkeypatch.setattr(db_models, "async_session_factory", sessions)
    bundle = object.__new__(LLMBundle)
    bundle.db = None
    bundle.tenant_id = uuid4().hex
    bundle.model_config = {"id": uuid4().hex, "llm_factory": "test-provider"}
    bundle.llm_name = "unpriced-test-model"
    bundle.langfuse = None
    result = ImageResult([GeneratedImage(b"private", "image/png")])
    bundle.mdl = MagicMock(async_generate=AsyncMock(side_effect=[result, ValueError("private")]))
    context = ImageUsageContext(actor_id=uuid4().hex, source="chat")
    assert await bundle.async_generate_image("private", usage_context=context) is result
    with pytest.raises(ValueError, match="private"):
        await bundle.async_generate_image("private", usage_context=context)
    condition = PlatformImageUsage.tenant_id == bundle.tenant_id
    async with sessions() as reader:
        rows = (await reader.scalars(sa.select(PlatformImageUsage).where(condition))).all()
        assert sorted((row.outcome, row.generated_images) for row in rows) == [("failed", 0), ("success", 1)]
        assert all(row.actor_id == context.actor_id and row.source == "chat" for row in rows)
        assert all(row.total_tokens is None and row.cost_usd is None and "private" not in repr(row.usage_details) for row in rows)
    async with sessions.begin() as cleanup:
        await cleanup.execute(sa.delete(PlatformImageUsage).where(condition))
