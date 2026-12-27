"""Add the index by migration, after a bootstrap that already created it, and refuse another one of its name."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from api.db.db_models import Base
from tests.support.database import _alembic_config, scratch_database

pytestmark = pytest.mark.integration

_START = "b327cd6f8ea4"
_PARENT = "2d8f61b7a3c5"
_REVISION = "5e8b27c4d9a1"
_DEFINITION = sa.text("SELECT indexdef FROM pg_indexes WHERE schemaname = 'usr_ai' AND indexname = 'ix_run_agent'")


def _cfg(db: sa.Connection) -> Config:
    cfg = _alembic_config()
    cfg.attributes["connection"] = db
    return cfg


@pytest.fixture
def ledger(tmp_path: Path, postgres_service: None) -> Iterator[sa.Engine]:
    with scratch_database(tmp_path, bootstrap=False) as engine:
        with engine.begin() as db:
            db.execute(sa.schema.CreateSchema("usr_ai"))
            command.stamp(_cfg(db), _START)
        yield engine


def _definition(engine: sa.Engine) -> str | None:
    with engine.connect() as reader:
        value: str | None = reader.scalar(_DEFINITION)
        return value


def test_migration_and_bootstrap_make_the_same_index(ledger: sa.Engine, bootstrapped_engine: sa.Engine) -> None:
    script = ScriptDirectory.from_config(_alembic_config())
    assert len(script.get_heads()) == 1
    assert _REVISION in {revision.revision for revision in script.walk_revisions()}
    assert script.get_revision(_REVISION).down_revision == _PARENT
    with ledger.begin() as db:
        command.upgrade(_cfg(db), _REVISION)
    expected = _definition(bootstrapped_engine)
    assert expected is not None and _definition(ledger) == expected
    with ledger.begin() as db:
        command.downgrade(_cfg(db), _PARENT)
    assert _definition(ledger) is None


def test_startup_from_before_the_ledger_reaches_this_revision(ledger: sa.Engine, bootstrapped_engine: sa.Engine) -> None:
    """Startup creates every missing table from the newest models and only then migrates."""
    runs = [table for table in Base.metadata.sorted_tables if table.name.startswith("t_ai_run") or table.name == "t_ai_canvas_run_scopes"]
    with ledger.begin() as db:
        Base.metadata.create_all(db, tables=runs)
    with ledger.begin() as db:
        command.upgrade(_cfg(db), _REVISION)
    assert _definition(ledger) == _definition(bootstrapped_engine)


def test_another_index_of_this_name_stops_the_upgrade(ledger: sa.Engine) -> None:
    with ledger.begin() as db:
        command.upgrade(_cfg(db), _PARENT)
        db.exec_driver_sql("CREATE INDEX ix_run_agent ON usr_ai.t_ai_runs ((target ->> 'id'))")
    with pytest.raises(RuntimeError, match="Incompatible index"), ledger.begin() as db:
        command.upgrade(_cfg(db), _REVISION)
