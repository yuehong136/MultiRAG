"""An upgrade preserves Langfuse connections, tenant lookup and operator-created indexes."""

from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory

from api.db.db_models import TenantLangfuse
from tests.support.database import _alembic_config, scratch_database
from tests.support.resource_journal import ResourceJournal

pytestmark = pytest.mark.integration
_PARENT = "5e8b27c4d9a1"
_REVISION = "6d62c380f9bf"
_OWNED = {f"ix_usr_ai_t_ai_tenant_langfuse_{field}" for field in ("secret_key", "public_key", "host")}


def _read(engine: sa.Engine) -> set[str]:
    with engine.connect() as db:
        names = sa.inspect(db).get_indexes(TenantLangfuse.__tablename__, schema="usr_ai")
        return {item["name"] for item in names}


def _migrate(engine: sa.Engine, *, reverse: bool) -> None:
    with engine.begin() as db:
        cfg = _alembic_config()
        cfg.attributes["connection"] = db
        if reverse:
            command.downgrade(cfg, _PARENT)
        else:
            command.upgrade(cfg, _REVISION)


def test_langfuse_index_ownership_and_reversible_upgrade(tmp_path: Path, postgres_service: None) -> None:
    script = ScriptDirectory.from_config(_alembic_config())
    assert len(script.get_heads()) == 1 and script.get_revision(_REVISION).down_revision == _PARENT
    with scratch_database(tmp_path) as engine:
        tenant = uuid4().hex
        ResourceJournal("langfuse-migration").event("reserve-sql", database=engine.url.database, tenant=tenant)
        with engine.begin() as db:
            db.execute(sa.insert(TenantLangfuse).values(tenant_id=tenant, host="fixture.invalid", secret_key="fixture-private", public_key="fixture-public"))
            db.exec_driver_sql("CREATE INDEX operator_host ON usr_ai.t_ai_tenant_langfuse (lower(host))")
        current = _read(engine)
        assert not current.intersection(_OWNED)
        assert {"ix_usr_ai_t_ai_tenant_langfuse_tenant_id", "operator_host"} <= current
        _migrate(engine, reverse=True)
        assert _read(engine) == current | _OWNED
        _migrate(engine, reverse=False)
        assert _read(engine) == current
        with engine.connect() as reader:
            assert reader.execute(sa.select(TenantLangfuse.public_key, TenantLangfuse.secret_key, TenantLangfuse.host).where(TenantLangfuse.tenant_id == tenant)).one() == (
                "fixture-public",
                "fixture-private",
                "fixture.invalid",
            )
        _migrate(engine, reverse=True)
        with engine.begin() as db:
            db.exec_driver_sql("DROP INDEX usr_ai.ix_usr_ai_t_ai_tenant_langfuse_host")
            db.exec_driver_sql("CREATE UNIQUE INDEX ix_usr_ai_t_ai_tenant_langfuse_host ON usr_ai.t_ai_tenant_langfuse (tenant_id,host)")
        with pytest.raises(RuntimeError, match="Incompatible Langfuse index"):
            _migrate(engine, reverse=False)
        assert _read(engine) == current | _OWNED
        with engine.connect() as reader:
            assert any(i["name"] == "ix_usr_ai_t_ai_tenant_langfuse_host" and i["unique"] for i in sa.inspect(reader).get_indexes(TenantLangfuse.__tablename__, schema="usr_ai"))
