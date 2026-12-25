"""Exercise the Run admission migration in independent disposable PostgreSQL databases."""

import json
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
from api.db.run_models import CanvasScope, Run, RunEvent, RunInteraction, RunIssuer, RunOutbox, RunRequest
from tests.support.database import _alembic_config, scratch_database

pytestmark = pytest.mark.integration

_PARENT = "b327cd6f8ea4"
_REVISION = "1adf052be406"
_TABLES = (RunIssuer, CanvasScope, Run, RunRequest, RunInteraction, RunEvent, RunOutbox)
_VERSION = sa.text("SELECT version_num FROM usr_ai.alembic_version")
_NOW = datetime(2026, 12, 22, 12, tzinfo=UTC)


def _cfg(db: sa.Connection) -> Config:
    cfg = _alembic_config()
    cfg.attributes["connection"] = db
    return cfg


@pytest.fixture
def ledger(tmp_path: Path, postgres_service: None) -> Iterator[sa.Engine]:
    with scratch_database(tmp_path, bootstrap=False) as engine:
        assert str(engine.url.database).startswith("multirag_test_")
        with engine.begin() as db:
            db.execute(sa.schema.CreateSchema("usr_ai"))
            db.exec_driver_sql("CREATE TABLE usr_ai.preexisting (id INTEGER PRIMARY KEY)")
            db.exec_driver_sql("INSERT INTO usr_ai.preexisting VALUES (17)")
            cfg = _cfg(db)
            command.stamp(cfg, _PARENT)
            command.upgrade(cfg, _REVISION)
        yield engine
        with engine.connect() as reader:
            assert reader.scalar(sa.text("SELECT id FROM usr_ai.preexisting")) == 17


def _layout(db: sa.Connection) -> dict[str, Any]:
    inspector = sa.inspect(db)
    result = {}
    for model in _TABLES:
        name = model.__tablename__
        columns = inspector.get_columns(name, schema="usr_ai")
        result[name] = {
            "columns": [(c["name"], c["type"].compile(dialect=db.dialect), c["nullable"], c["default"]) for c in columns],
            "primary_key": inspector.get_pk_constraint(name, schema="usr_ai"),
            "foreign_keys": {c["name"]: c for c in inspector.get_foreign_keys(name, schema="usr_ai")},
            "unique": {c["name"]: c for c in inspector.get_unique_constraints(name, schema="usr_ai")},
            "checks": {c["name"]: c for c in inspector.get_check_constraints(name, schema="usr_ai")},
            # A later revision adds this one. A bootstrap from the newest models already has it.
            "indexes": {c["name"]: c for c in inspector.get_indexes(name, schema="usr_ai") if c["name"] != "ix_run_agent"},
        }
    return result


@pytest.mark.parametrize("partial", [True, False], ids=["model-first-interrupted", "model-first-complete"])
def test_run_migration_matches_bootstrap_and_accepts_model_first(ledger: sa.Engine, bootstrapped_engine: sa.Engine, partial: bool, tmp_path: Path) -> None:
    revision = ScriptDirectory.from_config(_alembic_config()).get_revision(_REVISION)
    assert revision and revision.down_revision == _PARENT
    with bootstrapped_engine.connect() as fresh, ledger.connect() as upgraded:
        assert upgraded.scalar(_VERSION) == _REVISION
        observed = {"fresh": _layout(fresh), "incremental": _layout(upgraded)}
        assert observed["fresh"] == observed["incremental"]
        assert set(sa.inspect(upgraded).get_table_names(schema="usr_ai")) == {"preexisting", "alembic_version", *(model.__tablename__ for model in _TABLES)}
        assert all(upgraded.scalar(sa.select(sa.func.count()).select_from(model)) == 0 for model in _TABLES)
    with ledger.begin() as db:
        command.downgrade(_cfg(db), _PARENT)
    with ledger.connect() as reader:
        assert reader.scalar(_VERSION) == _PARENT
        assert set(sa.inspect(reader).get_table_names(schema="usr_ai")) == {"preexisting", "alembic_version"}
    # Check both an interrupted ORM bootstrap and a full model-first startup.
    with ledger.begin() as db:
        models = _TABLES[:3] if partial else _TABLES
        Base.metadata.create_all(db, tables=[Base.metadata.tables[f"usr_ai.{model.__tablename__}"] for model in models])
    with ledger.begin() as db:
        command.upgrade(_cfg(db), _REVISION)
        command.stamp(_cfg(db), _PARENT)
        command.upgrade(_cfg(db), _REVISION)
    with ledger.connect() as reader:
        assert reader.scalar(_VERSION) == _REVISION
        observed["replayed"] = _layout(reader)
        assert observed["replayed"] == observed["fresh"]
    (tmp_path / "ledger-layout.json").write_text(json.dumps(observed, indent=2, sort_keys=True), encoding="utf-8")


@pytest.mark.parametrize(
    ("kind", "ddl"),
    [
        ("columns", "ALTER TABLE usr_ai.t_ai_run_requests ALTER COLUMN actor_ref DROP NOT NULL"),
        ("constraints", "ALTER TABLE usr_ai.t_ai_runs DROP CONSTRAINT ck_run_terminal, ADD CONSTRAINT ck_run_terminal CHECK (TRUE)"),
        ("constraints", "ALTER TABLE usr_ai.t_ai_runs DROP CONSTRAINT fk_run_scope, ADD CONSTRAINT fk_run_scope FOREIGN KEY (scope_id) REFERENCES usr_ai.t_ai_canvas_run_scopes(id)"),
        ("indexes", "DROP INDEX usr_ai.uq_run_active_scope; CREATE UNIQUE INDEX uq_run_active_scope ON usr_ai.t_ai_runs (tenant_id, scope_id) WHERE terminal_at IS NOT NULL"),
        ("indexes", "DROP INDEX usr_ai.uq_run_terminal_event; CREATE INDEX uq_run_terminal_event ON usr_ai.t_ai_run_events (run_id) WHERE kind='run.completed'"),
    ],
)
def test_model_first_rejects_weakened_schema_without_advancing(ledger: sa.Engine, kind: str, ddl: str) -> None:
    with ledger.begin() as db:
        command.stamp(_cfg(db), _PARENT)
        db.exec_driver_sql(ddl)
    with pytest.raises(RuntimeError, match=f"Incompatible Run admission {kind}"), ledger.begin() as db:
        command.upgrade(_cfg(db), _REVISION)
    with ledger.connect() as reader:
        assert reader.scalar(_VERSION) == _PARENT


def _denied(db: sa.Connection, statement: sa.Executable, constraint: str) -> None:
    with pytest.raises(sa.exc.IntegrityError) as caught, db.begin_nested():
        db.execute(statement)
    assert isinstance(caught.value.orig, psycopg.IntegrityError)
    assert caught.value.orig.diag.constraint_name == constraint


def _scope() -> dict[str, Any]:
    return {"id": "scope", "tenant_id": "tenant", "history_key": "history", "agent_id": "agent", "actor_ref": "actor", "history_revision": 0, "origin": {}, "frozen": False}


def _waiting_run() -> dict[str, Any]:
    return {
        "id": "run",
        "tenant_id": "tenant",
        "scope_id": "scope",
        "turn_id": "turn",
        "actor_ref": "actor",
        "history_revision": 0,
        "target": {},
        "graph_digest": "a" * 64,
        "status": "waiting_input",
        "version": 4,
        "last_seq": 4,
        "fence": 1,
        "created_at": _NOW,
        "updated_at": _NOW,
    }


def test_admission_constraints_bind_the_history_wait_and_terminal(ledger: sa.Engine) -> None:
    scope, run = _scope(), _waiting_run()
    wait = {
        "id": "wait",
        "tenant_id": "tenant",
        "run_id": "run",
        "occurrence": 1,
        "revision": 1,
        "checkpoint": {},
        "checkpoint_digest": "d" * 64,
        "state": "open",
        "created_at": _NOW,
        "expires_at": _NOW + timedelta(minutes=10),
    }
    event = {"id": "intent", "tenant_id": "tenant", "run_id": "run", "kind": "run.cancel_requested", "seq": 5, "created_at": _NOW, "data": {}}
    with ledger.begin() as db:
        db.execute(sa.insert(CanvasScope).values(scope))
        _denied(db, sa.insert(CanvasScope).values(scope | {"id": "alias"}), "uq_canvas_run_history")
        db.execute(sa.insert(CanvasScope).values(scope | {"tenant_id": "other", "id": "elsewhere"}))
        _denied(db, sa.insert(Run).values(run | {"tenant_id": "other"}), "fk_run_scope")
    # The scope FK is committed. Only the competing active Run is uncommitted.
    rival = sa.insert(Run).values(run | {"id": "rival", "status": "queued"})
    with ledger.begin() as db:
        db.execute(sa.insert(Run).values(run))
        with pytest.raises(sa.exc.OperationalError) as blocked, ledger.begin() as contender:
            contender.exec_driver_sql("SET LOCAL lock_timeout = '300ms'")
            contender.execute(rival)
        assert isinstance(blocked.value.orig, psycopg.errors.LockNotAvailable)
        assert blocked.value.orig.sqlstate == "55P03"
    with ledger.begin() as db:
        _denied(db, rival, "uq_run_active_scope")
        _denied(db, sa.update(Run).values(terminal_at=_NOW), "ck_run_terminal")
        _denied(db, sa.update(Run).values(status="cancel_requested"), "ck_run_intent")
        db.execute(sa.insert(RunInteraction).values(wait))
        _denied(db, sa.insert(RunInteraction).values(wait | {"id": "another", "occurrence": 2}), "uq_run_open_interaction")
        _denied(db, sa.update(RunInteraction).values(applied_at=_NOW), "ck_run_interaction_result")
        db.execute(sa.update(RunInteraction).values(state="submitted", submission_id="answer", submitted_at=_NOW, response={"a": False}))
        _denied(db, sa.insert(RunInteraction).values(wait | {"id": "another"}), "uq_run_interaction_position")
        db.execute(sa.insert(RunInteraction).values(wait | {"id": "another", "occurrence": 2}))
        _denied(db, sa.update(RunInteraction).where(RunInteraction.id == "another").values(state="submitted", submission_id="answer", submitted_at=_NOW), "uq_run_interaction_submission")
        db.execute(sa.update(RunInteraction).where(RunInteraction.id == "another").values(state="cancelled"))
        db.execute(sa.insert(RunEvent).values(event))
        _denied(db, sa.insert(RunEvent).values(event | {"id": "again", "seq": 6}), "uq_run_cancel_event")
        _denied(db, sa.insert(RunEvent).values(event | {"id": "duplicate-seq", "kind": "run.cancelled"}), "uq_run_event_sequence")
        db.execute(sa.insert(RunEvent).values(event | {"id": "terminal", "kind": "run.cancelled", "seq": 6}))
        _denied(db, sa.insert(RunEvent).values(event | {"id": "second-terminal", "kind": "run.interrupted", "seq": 7}), "uq_run_terminal_event")
        _denied(db, sa.insert(RunOutbox).values(event_id="not-an-event", topic="event", next_at=_NOW), "fk_run_notification")
        db.execute(sa.insert(RunOutbox).values(event_id="terminal", topic="event", next_at=_NOW))
        _denied(db, sa.insert(RunOutbox).values(event_id="terminal", topic="event", next_at=_NOW), "t_ai_run_outbox_pkey")
        db.execute(
            sa.update(Run).values(status="cancelled", version=6, last_seq=6, terminal_at=_NOW, cancel_at=_NOW, cancel_cutoff=_NOW + timedelta(seconds=30), cancel_actor="actor", cancel_reason="user")
        )
        db.execute(sa.insert(Run).values(run | {"id": "new", "previous_id": "run", "status": "queued"}))
    with pytest.raises(RuntimeError, match="Cannot discard"), ledger.begin() as db:
        command.downgrade(_cfg(db), _PARENT)
    with ledger.connect() as reader:
        assert reader.scalar(_VERSION) == _REVISION
        assert dict(reader.execute(sa.select(Run.id, Run.status)).all()) == {"run": "cancelled", "new": "queued"}
        assert reader.scalar(sa.select(RunOutbox.event_id)) == "terminal"


def _reservation() -> dict[str, Any]:
    return {
        "id": "request",
        "generation": "g",
        "batch": _NOW.date(),
        "reservation_id": "ticket",
        "tenant_id": "tenant",
        "actor_ref": "actor",
        "operation": "message",
        "binding": {},
        "origin_digest": "a" * 64,
        "key_version": "v1",
        "key_fp": "f" * 64,
        "sealed_key": "synthetic",
        "canonical_version": 1,
        "issued_at": _NOW,
        "first_until": _NOW + timedelta(minutes=10),
        "replay_until": _NOW + timedelta(days=1),
        "retain_until": _NOW + timedelta(days=7),
    }


def test_receipt_first_use_window_includes_issuance_and_excludes_expiry(ledger: sa.Engine) -> None:
    with ledger.begin() as db:
        db.execute(sa.insert(CanvasScope).values(_scope()))
        db.execute(sa.insert(Run).values(_waiting_run()))
        for offset in (-1, 0, 599_999_999, 600_000_000):
            reservation = _reservation() | {"id": str(offset), "reservation_id": str(offset)}
            db.execute(sa.insert(RunRequest).values(reservation))
            decision = sa.update(RunRequest).where(RunRequest.id == str(offset)).values(accepted_at=_NOW + timedelta(microseconds=offset), request_digest="d" * 64, run_id="run", sealed_key=None)
            if offset in {-1, 600_000_000}:
                _denied(db, decision, "ck_run_receipt")
            else:
                db.execute(decision)
    with ledger.connect() as reader:
        accepted = dict(reader.execute(sa.select(RunRequest.id, RunRequest.accepted_at)).all())
        assert accepted == {"-1": None, "0": _NOW, "599999999": _NOW + timedelta(microseconds=599_999_999), "600000000": None}


def test_downgrade_serializes_with_first_reservation_and_keeps_the_tombstone(ledger: sa.Engine) -> None:
    reservation = _reservation()
    with ledger.begin() as writer:
        writer.execute(sa.insert(RunRequest).values(reservation))
        _denied(writer, sa.insert(RunRequest).values(reservation | {"id": "retry", "operation": "cancel", "key_version": "v2", "actor_ref": "admin"}), "uq_run_reservation")
        _denied(writer, sa.update(RunRequest).values(closed_at=_NOW), "ck_run_seal")
        _denied(writer, sa.update(RunRequest).values(replay_until=_NOW), "ck_run_windows")
        writer.execute(sa.update(RunRequest).values(closed_at=_NOW, sealed_key=None))
        _denied(writer, sa.update(RunRequest).values(accepted_at=_NOW, request_digest="d", run_id="x"), "ck_run_receipt")
        with pytest.raises(sa.exc.OperationalError) as blocked, ledger.begin() as contender:
            contender.exec_driver_sql("SET LOCAL lock_timeout = '300ms'")
            command.downgrade(_cfg(contender), _PARENT)
        assert isinstance(blocked.value.orig, psycopg.errors.LockNotAvailable)
        assert blocked.value.orig.sqlstate == "55P03"
    with pytest.raises(RuntimeError, match="Cannot discard"), ledger.begin() as db:
        command.downgrade(_cfg(db), _PARENT)
    with ledger.connect() as reader:
        assert reader.scalar(_VERSION) == _REVISION
        assert reader.execute(sa.select(RunRequest.closed_at, RunRequest.accepted_at, RunRequest.sealed_key)).one() == (_NOW, None, None)
