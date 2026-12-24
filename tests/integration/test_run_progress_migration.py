"""Build the progress tables by migration, by an ORM bootstrap and over a weakened copy."""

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
from api.db.run_models import CanvasScope, Run, RunNodeResult, RunProgress
from tests.support.database import _alembic_config, scratch_database

pytestmark = pytest.mark.integration

_START = "b327cd6f8ea4"
_PARENT = "1adf052be406"
_REVISION = "7c30e5a9d418"
_TABLES = ("t_ai_run_progress", "t_ai_run_node_results")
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
    result = {}
    with engine.connect() as db:
        inspector = sa.inspect(db)
        for name in _TABLES:
            result[name] = {
                "columns": [(c["name"], c["type"].compile(dialect=db.dialect), c["nullable"], c["default"]) for c in inspector.get_columns(name, schema="usr_ai")],
                "primary_key": inspector.get_pk_constraint(name, schema="usr_ai"),
                "foreign_keys": inspector.get_foreign_keys(name, schema="usr_ai"),
                "unique": inspector.get_unique_constraints(name, schema="usr_ai"),
                "checks": inspector.get_check_constraints(name, schema="usr_ai"),
                "indexes": inspector.get_indexes(name, schema="usr_ai"),
            }
    return result


def test_migration_matches_bootstrap_and_accepts_model_first(ledger: sa.Engine, bootstrapped_engine: sa.Engine) -> None:
    script = ScriptDirectory.from_config(_alembic_config())
    assert script.get_heads() == [_REVISION] and script.get_revision(_REVISION).down_revision == _PARENT
    expected = _layout(bootstrapped_engine)
    assert _layout(ledger) == expected
    for count in (0, 1, 2):
        with ledger.begin() as db:
            command.downgrade(_cfg(db), _PARENT)
            assert not {*_TABLES} & {*sa.inspect(db).get_table_names(schema="usr_ai")}
            Base.metadata.create_all(db, tables=[Base.metadata.tables[f"usr_ai.{name}"] for name in _TABLES[:count]])
        with ledger.begin() as db:
            command.upgrade(_cfg(db), _REVISION)
        assert _version(ledger) == _REVISION and _layout(ledger) == expected


@pytest.mark.parametrize(
    ("kind", "ddl"),
    [
        ("columns", "ALTER TABLE usr_ai.t_ai_run_node_results ALTER COLUMN document DROP NOT NULL"),
        ("columns", "ALTER TABLE usr_ai.t_ai_run_progress ALTER COLUMN document TYPE JSONB USING document::jsonb"),
        ("constraints", "ALTER TABLE usr_ai.t_ai_run_progress DROP CONSTRAINT ck_run_progress_step, ADD CONSTRAINT ck_run_progress_step CHECK (step >= 0)"),
        ("constraints", "ALTER TABLE usr_ai.t_ai_run_node_results DROP CONSTRAINT fk_run_node_result"),
        ("constraints", "ALTER TABLE usr_ai.t_ai_run_progress DROP CONSTRAINT fk_run_progress, ADD CONSTRAINT fk_run_progress FOREIGN KEY (run_id) REFERENCES usr_ai.t_ai_runs(id)"),
    ],
)
def test_model_first_rejects_a_weakened_table(ledger: sa.Engine, kind: str, ddl: str) -> None:
    with ledger.begin() as db:
        command.stamp(_cfg(db), _PARENT)
        db.exec_driver_sql(ddl)
    with pytest.raises(RuntimeError, match=f"Incompatible Run progress {kind}"), ledger.begin() as db:
        command.upgrade(_cfg(db), _REVISION)
    assert _version(ledger) == _PARENT


def _denied(db: sa.Connection, statement: sa.Executable, constraint: str) -> None:
    with pytest.raises(sa.exc.IntegrityError) as caught, db.begin_nested():
        db.execute(statement)
    assert isinstance(caught.value.orig, psycopg.IntegrityError) and caught.value.orig.diag.constraint_name == constraint


def test_constraints_and_downgrade_keep_saved_work(ledger: sa.Engine) -> None:
    run = {"id": "run", "tenant_id": "tenant", "scope_id": "scope", "turn_id": "turn", "actor_ref": "actor", "history_revision": 0, "target": {}, "graph_digest": "a" * 64}
    row = {"run_id": "run", "tenant_id": "tenant", "step": 0, "graph_digest": "a" * 64, "event_seq": 2, "saved_at": _NOW}
    node = {"run_id": "run", "step": 1, "node_id": "begin", "document": "{}", "digest": "b" * 64, "saved_at": _NOW}
    with ledger.begin() as db:
        db.execute(sa.insert(CanvasScope).values(id="scope", tenant_id="tenant", history_key="h", agent_id="agent", actor_ref="actor", history_revision=0, origin={}, frozen=False))
        db.execute(sa.insert(Run).values(run | {"status": "running", "version": 2, "last_seq": 2, "fence": 1, "created_at": _NOW, "updated_at": _NOW}))
        _denied(db, sa.insert(RunProgress).values(row | {"tenant_id": "other"}), "fk_run_progress")
        _denied(db, sa.insert(RunProgress).values(row | {"document": "{}", "digest": "b" * 64}), "ck_run_progress_step")
        _denied(db, sa.insert(RunProgress).values(row | {"step": 1}), "ck_run_progress_step")
        db.execute(sa.insert(RunProgress).values(row))
        _denied(db, sa.update(RunProgress).values(step=1, document="{}"), "ck_run_progress_step")
        db.execute(sa.update(RunProgress).values(step=1, document="{}", digest="b" * 64))
        _denied(db, sa.insert(RunNodeResult).values(node | {"step": 2}), "fk_run_node_result")
        db.execute(sa.insert(RunNodeResult).values(node))
        # A step cannot advance and leave the results of the previous one behind.
        _denied(db, sa.update(RunProgress).values(step=2), "fk_run_node_result")
    with pytest.raises(RuntimeError, match="Cannot discard"), ledger.begin() as db:
        command.downgrade(_cfg(db), _PARENT)
    with ledger.connect() as reader:
        assert reader.scalar(sa.select(RunNodeResult.document)) == "{}"
    assert _version(ledger) == _REVISION
