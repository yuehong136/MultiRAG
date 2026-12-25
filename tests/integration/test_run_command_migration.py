"""Build the tables of turns and commands by migration, by an ORM bootstrap and beside an older ledger."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from api.db.db_models import Base
from api.db.run_models import CanvasScope, Run, RunCommand, RunPermit, RunReceipt, RunSend, RunToolCall, RunTurn
from tests.support.database import _alembic_config, scratch_database

pytestmark = pytest.mark.integration

_START = "b327cd6f8ea4"
_PARENT = "9b4e27d1c6f3"
_REVISION = "2d8f61b7a3c5"
_MODELS = (RunTurn, RunCommand, RunToolCall, RunPermit, RunSend, RunReceipt)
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
            model.__tablename__: {
                "columns": [(c["name"], c["type"].compile(dialect=db.dialect), c["nullable"], c["default"]) for c in inspector.get_columns(model.__tablename__, schema="usr_ai")],
                "primary_key": inspector.get_pk_constraint(model.__tablename__, schema="usr_ai"),
                "foreign_keys": inspector.get_foreign_keys(model.__tablename__, schema="usr_ai"),
                "unique": inspector.get_unique_constraints(model.__tablename__, schema="usr_ai"),
                "checks": inspector.get_check_constraints(model.__tablename__, schema="usr_ai"),
                "indexes": inspector.get_indexes(model.__tablename__, schema="usr_ai"),
            }
            for model in _MODELS
        }


def test_migration_matches_bootstrap_and_accepts_model_first(ledger: sa.Engine, bootstrapped_engine: sa.Engine) -> None:
    script = ScriptDirectory.from_config(_alembic_config())
    assert script.get_heads() == [_REVISION] and script.get_revision(_REVISION).down_revision == _PARENT
    expected = _layout(bootstrapped_engine)
    assert _layout(ledger) == expected
    # Startup may have created none, all or, after an interruption, some of them.
    for created in ((), _MODELS, _MODELS[:2]):
        with ledger.begin() as db:
            command.downgrade(_cfg(db), _PARENT)
            assert not {model.__tablename__ for model in _MODELS} & set(sa.inspect(db).get_table_names(schema="usr_ai"))
            Base.metadata.create_all(db, tables=[Base.metadata.tables[f"usr_ai.{model.__tablename__}"] for model in created])
        with ledger.begin() as db:
            command.upgrade(_cfg(db), _REVISION)
        assert _version(ledger) == _REVISION and _layout(ledger) == expected


def test_startup_from_before_the_ledger_reaches_this_revision(tmp_path: Path, postgres_service: None, bootstrapped_engine: sa.Engine) -> None:
    """Startup creates every missing table from the newest models and only then migrates."""
    runs = [table for table in Base.metadata.sorted_tables if table.name.startswith("t_ai_run") or table.name == "t_ai_canvas_run_scopes"]
    assert len(runs) >= 15
    with scratch_database(tmp_path, bootstrap=False) as engine:
        with engine.begin() as db:
            db.execute(sa.schema.CreateSchema("usr_ai"))
            command.stamp(_cfg(db), _START)
            Base.metadata.create_all(db, tables=runs)
        with engine.begin() as db:
            command.upgrade(_cfg(db), _REVISION)
        assert _version(engine) == _REVISION and _layout(engine) == _layout(bootstrapped_engine)


@pytest.mark.parametrize(
    ("kind", "table", "ddl"),
    [
        ("columns", "t_ai_run_turns", "ALTER COLUMN document DROP NOT NULL"),
        ("columns", "t_ai_run_commands", "ALTER COLUMN business_key TYPE TEXT"),
        ("constraints", "t_ai_run_permits", "DROP CONSTRAINT uq_run_permit_command"),
        ("constraints", "t_ai_run_sends", "DROP CONSTRAINT ck_run_send_attempt, ADD CONSTRAINT ck_run_send_attempt CHECK (attempt >= 1 AND fence > 0)"),
        ("constraints", "t_ai_run_tool_calls", "DROP CONSTRAINT ck_run_tool_call_role, ADD CONSTRAINT ck_run_tool_call_role CHECK (slot >= 0)"),
        ("constraints", "t_ai_run_receipts", "DROP CONSTRAINT fk_run_receipt_command"),
    ],
)
def test_model_first_rejects_a_weakened_table(ledger: sa.Engine, kind: str, table: str, ddl: str) -> None:
    with ledger.begin() as db:
        command.stamp(_cfg(db), _PARENT)
        db.exec_driver_sql(f"ALTER TABLE usr_ai.{table} {ddl}")
    with pytest.raises(RuntimeError, match=f"Incompatible Run command {kind} on {table}"), ledger.begin() as db:
        command.upgrade(_cfg(db), _REVISION)
    assert _version(ledger) == _PARENT


def test_model_first_rejects_a_business_key_that_can_be_taken_twice(ledger: sa.Engine) -> None:
    with ledger.begin() as db:
        command.stamp(_cfg(db), _PARENT)
        db.exec_driver_sql("DROP INDEX usr_ai.uq_run_command_key")
        db.exec_driver_sql("CREATE UNIQUE INDEX uq_run_command_key ON usr_ai.t_ai_run_commands (account_ref, operation, business_key) WHERE state = 'open'")
    with pytest.raises(RuntimeError, match="Incompatible Run command indexes"), ledger.begin() as db:
        command.upgrade(_cfg(db), _REVISION)


def _denied(db: sa.Connection, statement: sa.Executable, constraint: str) -> None:
    with pytest.raises(sa.exc.IntegrityError) as caught, db.begin_nested():
        db.execute(statement)
    assert isinstance(caught.value.orig, psycopg.IntegrityError) and caught.value.orig.diag.constraint_name == constraint


def test_constraints_and_downgrade_keep_the_evidence(ledger: sa.Engine) -> None:
    run = {"id": "run", "tenant_id": "tenant", "scope_id": "scope", "turn_id": "turn", "actor_ref": "actor", "history_revision": 0, "target": {}, "graph_digest": "a" * 64}
    place = {"run_id": "run", "step": 1, "node_id": "node", "turn": 0, "tenant_id": "tenant"}
    asked: dict[str, Any] = {
        "id": "first",
        "tenant_id": "tenant",
        "run_id": "run",
        "account_ref": "account",
        "operation": "pay",
        "business_key": "k",
        "args_digest": "a",
        "policy_revision": "1",
        "state": "open",
        "created_at": _NOW,
    }
    permit = {"id": "permit", "command_id": "first", "fence": 1, "args_digest": "a", "policy_revision": "1", "issued_at": _NOW, "send_before": _NOW + timedelta(seconds=10)}
    with ledger.begin() as db:
        db.execute(sa.insert(CanvasScope).values(id="scope", tenant_id="tenant", history_key="h", agent_id="agent", actor_ref="actor", history_revision=0, origin={}, frozen=False))
        db.execute(sa.insert(Run).values(run | {"status": "queued", "version": 2, "last_seq": 2, "fence": 0, "created_at": _NOW, "updated_at": _NOW}))
        _denied(db, sa.insert(RunTurn).values(place | {"tenant_id": "other", "document": "{}", "digest": "a", "saved_at": _NOW}), "fk_run_turn")
        db.execute(sa.insert(RunCommand).values(asked))
        # Whoever comes second under the same key finds the first, whatever tenant it belongs to.
        _denied(db, sa.insert(RunCommand).values(asked | {"id": "second"}), "uq_run_command_key")
        _denied(db, sa.insert(RunCommand).values(asked | {"id": "second", "business_key": "other", "state": "applied"}), "ck_run_command_settled")
        for state in ("applied", "unknown", "conflict"):
            db.execute(sa.update(RunCommand).values(state=state, settled_at=_NOW))
            _denied(db, sa.insert(RunCommand).values(asked | {"id": "second"}), "uq_run_command_key")
        for state in ("not_applied", "withdrawn"):
            db.execute(sa.update(RunCommand).values(state=state, settled_at=_NOW))
            with db.begin_nested() as again:
                db.execute(sa.insert(RunCommand).values(asked | {"id": "second"}))
                again.rollback()
        db.execute(sa.update(RunCommand).values(state="open", settled_at=None))
        call = place | {"slot": 0, "tool": "mcp-a/pay", "args_digest": "a"}
        _denied(db, sa.insert(RunToolCall).values(call | {"command_id": "first"}), "ck_run_tool_call_role")
        _denied(db, sa.insert(RunToolCall).values(call | {"document": "{}", "digest": "a"}), "ck_run_tool_call_result")
        db.execute(sa.insert(RunToolCall).values(call | {"command_id": "first", "role": "issuer"}))
        db.execute(sa.insert(RunPermit).values(permit))
        # Not even the same person, with the same approval, gets a second one.
        _denied(db, sa.insert(RunPermit).values(permit | {"id": "another"}), "uq_run_permit_command")
        _denied(db, sa.update(RunPermit).values(send_before=_NOW), "ck_run_permit")
        db.execute(sa.insert(RunSend).values(permit_id="permit", attempt=1, fence=1, started_at=_NOW))
        _denied(db, sa.insert(RunSend).values(permit_id="permit", attempt=4, fence=1, started_at=_NOW), "ck_run_send_attempt")
        _denied(db, sa.update(RunSend).values(outcome="applied"), "ck_run_send_outcome")
        db.execute(sa.insert(RunReceipt).values(command_id="first", source="lookup", proof_digest="p", verdict="applied", observed_at=_NOW))
    with pytest.raises(RuntimeError, match="Cannot discard"), ledger.begin() as db:
        command.downgrade(_cfg(db), _PARENT)
    with ledger.connect() as reader:
        assert reader.scalar(sa.select(RunPermit.id)) == "permit"
    assert _version(ledger) == _REVISION
