"""Build the lease table by migration, by an ORM bootstrap and beside an older ledger."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from api.db.db_models import Base
from api.db.run_models import CanvasScope, Run, RunLease
from tests.support.database import _alembic_config, scratch_database

pytestmark = pytest.mark.integration

_START = "b327cd6f8ea4"
_PARENT = "7c30e5a9d418"
_REVISION = "9b4e27d1c6f3"
_TABLE = "t_ai_run_leases"
_NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)


def _cfg(db: sa.Connection) -> Config:
    cfg = _alembic_config()
    cfg.attributes["connection"] = db
    return cfg


def _version(engine: sa.Engine) -> str | None:
    with engine.connect() as reader:
        value: str | None = reader.scalar(sa.text("SELECT version_num FROM usr_ai.alembic_version"))
        return value


@pytest.fixture
def ledger(tmp_path: Path, postgres_service: None) -> Iterator[sa.Engine]:
    with scratch_database(tmp_path, bootstrap=False) as engine:
        with engine.begin() as db:
            db.execute(sa.schema.CreateSchema("usr_ai"))
            command.stamp(_cfg(db), _START)
            command.upgrade(_cfg(db), _REVISION)
        yield engine


def _layout(engine: sa.Engine) -> dict[str, Any]:
    with engine.connect() as db:
        inspector = sa.inspect(db)
        return {
            "columns": [(c["name"], c["type"].compile(dialect=db.dialect), c["nullable"], c["default"]) for c in inspector.get_columns(_TABLE, schema="usr_ai")],
            "primary_key": inspector.get_pk_constraint(_TABLE, schema="usr_ai"),
            "foreign_keys": inspector.get_foreign_keys(_TABLE, schema="usr_ai"),
            "unique": inspector.get_unique_constraints(_TABLE, schema="usr_ai"),
            "checks": inspector.get_check_constraints(_TABLE, schema="usr_ai"),
            "indexes": inspector.get_indexes(_TABLE, schema="usr_ai"),
        }


def test_migration_matches_bootstrap_and_accepts_model_first(ledger: sa.Engine, bootstrapped_engine: sa.Engine) -> None:
    script = ScriptDirectory.from_config(_alembic_config())
    assert script.get_heads() == [_REVISION] and script.get_revision(_REVISION).down_revision == _PARENT
    expected = _layout(bootstrapped_engine)
    assert _layout(ledger) == expected
    for model_first in (False, True):
        with ledger.begin() as db:
            command.downgrade(_cfg(db), _PARENT)
            assert _TABLE not in sa.inspect(db).get_table_names(schema="usr_ai")
            if model_first:
                Base.metadata.create_all(db, tables=[Base.metadata.tables[f"usr_ai.{_TABLE}"]])
        with ledger.begin() as db:
            command.upgrade(_cfg(db), _REVISION)
        assert _version(ledger) == _REVISION and _layout(ledger) == expected


def test_startup_from_before_the_ledger_reaches_this_revision(tmp_path: Path, postgres_service: None, bootstrapped_engine: sa.Engine) -> None:
    """Startup creates every missing table from the newest models and only then migrates."""
    runs = [table for table in Base.metadata.sorted_tables if table.name.startswith("t_ai_run") or table.name == "t_ai_canvas_run_scopes"]
    assert len(runs) >= 9
    with scratch_database(tmp_path, bootstrap=False) as engine:
        with engine.begin() as db:
            db.execute(sa.schema.CreateSchema("usr_ai"))
            command.stamp(_cfg(db), _START)
            Base.metadata.create_all(db, tables=runs)
        with engine.begin() as db:
            command.upgrade(_cfg(db), _REVISION)
        assert _version(engine) == _REVISION and _layout(engine) == _layout(bootstrapped_engine)


@pytest.mark.parametrize(
    ("kind", "ddl"),
    [
        ("columns", "ALTER TABLE usr_ai.t_ai_run_leases ALTER COLUMN takeovers DROP NOT NULL"),
        ("columns", "ALTER TABLE usr_ai.t_ai_run_leases ALTER COLUMN principal TYPE JSON USING principal::json"),
        ("constraints", "ALTER TABLE usr_ai.t_ai_run_leases DROP CONSTRAINT ck_run_lease, ADD CONSTRAINT ck_run_lease CHECK (takeovers >= 0)"),
        ("constraints", "ALTER TABLE usr_ai.t_ai_run_leases DROP CONSTRAINT fk_run_lease, ADD CONSTRAINT fk_run_lease FOREIGN KEY (run_id) REFERENCES usr_ai.t_ai_runs(id)"),
        ("indexes", "CREATE INDEX extra ON usr_ai.t_ai_run_leases (until)"),
    ],
)
def test_model_first_rejects_a_weakened_table(ledger: sa.Engine, kind: str, ddl: str) -> None:
    with ledger.begin() as db:
        command.stamp(_cfg(db), _PARENT)
        db.exec_driver_sql(ddl)
    with pytest.raises(RuntimeError, match=f"Incompatible Run lease {kind}"), ledger.begin() as db:
        command.upgrade(_cfg(db), _REVISION)
    assert _version(ledger) == _PARENT


def _denied(db: sa.Connection, statement: sa.Executable, constraint: str) -> None:
    with pytest.raises(sa.exc.IntegrityError) as caught, db.begin_nested():
        db.execute(statement)
    assert isinstance(caught.value.orig, psycopg.IntegrityError) and caught.value.orig.diag.constraint_name == constraint


def test_constraints_and_downgrade_keep_the_accepted_person(ledger: sa.Engine) -> None:
    run = {"id": "run", "tenant_id": "tenant", "scope_id": "scope", "turn_id": "turn", "actor_ref": "actor", "history_revision": 0, "target": {}, "graph_digest": "a" * 64}
    row: dict[str, Any] = {"run_id": "run", "tenant_id": "tenant", "principal": {"source": "web_session", "user_id": "a"}, "takeovers": 0}
    with ledger.begin() as db:
        db.execute(sa.insert(CanvasScope).values(id="scope", tenant_id="tenant", history_key="h", agent_id="agent", actor_ref="actor", history_revision=0, origin={}, frozen=False))
        db.execute(sa.insert(Run).values(run | {"status": "queued", "version": 2, "last_seq": 2, "fence": 0, "created_at": _NOW, "updated_at": _NOW}))
        _denied(db, sa.insert(RunLease).values(row | {"tenant_id": "other"}), "fk_run_lease")
        _denied(db, sa.insert(RunLease).values(row | {"owner": "host"}), "ck_run_lease")
        _denied(db, sa.insert(RunLease).values(row | {"until": _NOW, "engine": 2}), "ck_run_lease")
        _denied(db, sa.insert(RunLease).values(row | {"owner": "host", "until": _NOW}), "ck_run_lease")
        _denied(db, sa.insert(RunLease).values(row | {"takeovers": -1}), "ck_run_lease")
        db.execute(sa.insert(RunLease).values(row))
        db.execute(sa.update(RunLease).values(owner="host", until=_NOW, engine=2))
    with pytest.raises(RuntimeError, match="Cannot discard"), ledger.begin() as db:
        command.downgrade(_cfg(db), _PARENT)
    with ledger.connect() as reader:
        assert reader.scalar(sa.select(RunLease.owner)) == "host"
    assert _version(ledger) == _REVISION
