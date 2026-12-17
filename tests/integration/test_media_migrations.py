"""Old gateway rows, private media history and downgrade boundaries in an owned database."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext

from api.db.db_models import GatewayDailyUsage, GatewayKey, ImageBatch, PlatformImageUsage, VideoJob
from tests.support.database import _alembic_config, scratch_database

pytestmark = pytest.mark.integration

_BEFORE_MEDIA = "c7e9b1d3f5a7"
_BEFORE_POLLING = "cc310d5ab54e"
_MEDIA = "e51217aa64bf"


def _revision(connection: sa.Connection) -> str | None:
    return MigrationContext.configure(connection, opts={"version_table_schema": "usr_ai"}).get_current_revision()


def test_media_upgrade_keeps_history_and_refuses_data_loss(postgres_service: None, tmp_path: Path) -> None:
    now = datetime(2026, 12, 17, tzinfo=UTC)
    cfg = _alembic_config()
    with scratch_database(tmp_path) as engine:
        with engine.begin() as connection:
            cfg.attributes["connection"] = connection
            # Restrict the round trip to these five revisions even as unrelated heads advance.
            command.stamp(cfg, _MEDIA, purge=True)
            command.downgrade(cfg, _BEFORE_MEDIA)
            assert _revision(connection) == _BEFORE_MEDIA
            keys = sa.Table(GatewayKey.__tablename__, sa.MetaData(schema="usr_ai"), autoload_with=connection)
            daily = sa.Table(GatewayDailyUsage.__tablename__, sa.MetaData(schema="usr_ai"), autoload_with=connection)
            assert "ipm_limit" not in keys.c and "image_spend" not in daily.c
            connection.execute(keys.insert().values(id="key", tenant_id="t", name="old", secret_hash="a" * 64, created_by="owner"))
            connection.execute(daily.insert().values(id="day", tenant_id="t", date=now.date(), key_id="key", key_name="old", endpoint="images.edits", spend=Decimal("0.125")))
        with engine.begin() as connection:
            cfg.attributes["connection"] = connection
            command.upgrade(cfg, _BEFORE_POLLING)
            batches = sa.Table(ImageBatch.__tablename__, sa.MetaData(schema="usr_ai"), autoload_with=connection)
            assert "upstream_id" not in batches.c and "next_poll_at" not in batches.c
            common = {
                "tenant_id": "t",
                "owner_id": "owner",
                "request_id": "req",
                "fingerprint": "f" * 64,
                "created_at": now,
                "model_id": "m",
                "model_name": "example",
                "provider": "test",
            }
            connection.execute(batches.insert().values(**common, id="batch", source="studio", prompt="keep", state="succeeded", saved=True, input_ids=[], params={}, images=[{"id": "art"}]))
        with engine.begin() as connection:
            cfg.attributes["connection"] = connection
            command.upgrade(cfg, _MEDIA)

        with engine.connect() as reader:
            assert _revision(reader) == _MEDIA
            assert reader.execute(sa.select(GatewayKey.name, GatewayKey.ipm_limit)).one() == ("old", None)
            assert reader.execute(sa.select(GatewayDailyUsage.spend, GatewayDailyUsage.image_spend)).one() == (Decimal("0.125"), Decimal("0.125"))
            assert reader.execute(sa.select(ImageBatch.images, ImageBatch.saved, ImageBatch.upstream_id, ImageBatch.next_poll_at)).one() == ([{"id": "art"}], True, None, None)
            for model in (ImageBatch, VideoJob, PlatformImageUsage):
                restored = sa.Table(model.__tablename__, sa.MetaData(schema="usr_ai"), autoload_with=reader)
                expected = model.__table__
                assert set(restored.c.keys()) == set(expected.c.keys())
                for column in expected.c:
                    actual = restored.c[column.name]
                    assert actual.type.compile(dialect=reader.dialect) == column.type.compile(dialect=reader.dialect)
                    assert actual.nullable == column.nullable
                assert {index.name for index in restored.indexes} == {index.name for index in expected.indexes}

        with engine.begin() as connection:
            cfg.attributes["connection"] = connection

            def refused(reason: str) -> None:
                with pytest.raises(RuntimeError, match=reason), connection.begin_nested():
                    command.downgrade(cfg, _BEFORE_MEDIA)
                assert _revision(connection) == _MEDIA

            connection.execute(sa.update(ImageBatch).values(upstream_id="paid", next_poll_at=now))
            refused("accepted image operations")
            assert connection.scalar(sa.select(ImageBatch.upstream_id)) == "paid"
            connection.execute(sa.update(ImageBatch).values(upstream_id=None, next_poll_at=None))
            refused("image batches")
            assert connection.scalar(sa.select(ImageBatch.prompt)) == "keep"
            connection.execute(sa.delete(ImageBatch).where(ImageBatch.id == "batch"))
            connection.execute(sa.insert(VideoJob).values(**common, id="video", scope="platform", state="running", updated_at=now, call_name="example", seconds=5, size="1280x720"))
            refused("video jobs")
            assert connection.scalar(sa.select(VideoJob.id)) == "video"
            connection.execute(sa.delete(VideoJob).where(VideoJob.id == "video"))
            connection.execute(
                sa.insert(PlatformImageUsage).values(
                    id="attempt",
                    tenant_id="t",
                    source="studio",
                    operation="generate",
                    provider="test",
                    model_name="example",
                    started_at=now,
                    duration_ms=10,
                    outcome="success",
                    input_images=0,
                    generated_images=1,
                    usage_details={},
                )
            )
            refused("platform image usage")
        with engine.connect() as reader:
            assert _revision(reader) == _MEDIA
            assert reader.scalar(sa.select(PlatformImageUsage.generated_images)) == 1
            assert reader.scalar(sa.select(GatewayDailyUsage.image_spend)) == Decimal("0.125")
