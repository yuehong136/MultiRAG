"""Database ordering barriers in a scratch database, never application hooks."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa

from api.db.run_models import RunRequest
from tests.support.run_admission import Lab, Replica

_TRIGGER = "admission_pause"
_RECEIPTS = "usr_ai.t_ai_run_requests"
_LOCK = 17245637


def state(lab: Lab, ref: str) -> dict[str, Any]:
    with lab.engine.connect() as reader:
        query = sa.select(
            RunRequest.id,
            RunRequest.issued_at,
            RunRequest.first_until,
            RunRequest.replay_until,
            RunRequest.accepted_at,
            RunRequest.closed_at,
            RunRequest.run_id,
            RunRequest.sealed_key.is_not(None).label("recoverable"),
            sa.func.clock_timestamp().label("db_time"),
        ).where(RunRequest.id == ref)
        row = dict(reader.execute(query).mappings().one())
        lab.record("request", **row)
        return row


def shorten(lab: Lab, ref: str, seconds: float) -> datetime:
    """Move only this synthetic reservation. The application clock is real."""
    with lab.engine.begin() as db:
        now = db.execute(sa.select(sa.func.clock_timestamp(type_=sa.DateTime(timezone=True)))).scalar_one()
        assert now
        end = now + timedelta(seconds=seconds)
        db.execute(sa.update(RunRequest).where(RunRequest.id == ref).values(issued_at=end - timedelta(minutes=10), first_until=end))
    deadline: datetime = state(lab, ref)["first_until"]
    return deadline


def cross(db: sa.Connection, deadline: datetime) -> None:
    db.execute(sa.text("SELECT pg_sleep(greatest(0, extract(epoch FROM (CAST(:deadline AS timestamptz)-clock_timestamp())))+0.02)"), {"deadline": deadline})
    assert db.execute(sa.select(sa.func.clock_timestamp(type_=sa.DateTime(timezone=True)))).scalar_one() >= deadline


def blocked(lab: Lab, server: Replica | None, blocker: int | None = None) -> int:
    name = server.name if server else "admission-trusted-host"
    until = time.monotonic() + 4
    with lab.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as reader:
        while time.monotonic() < until:
            rows = reader.execute(
                sa.text("SELECT pid, pg_blocking_pids(pid) FROM pg_stat_activity WHERE datname=current_database() AND application_name=:name AND wait_event_type='Lock'"), {"name": name}
            )
            for pid, blockers in rows:
                assert isinstance(pid, int) and isinstance(blockers, list)
                if blockers and (blocker is None or blocker in blockers):
                    lab.record("blocked", pid=pid, blockers=blockers, server=name)
                    return pid
            time.sleep(0.01)
    raise AssertionError("SQL did not reach the expected lock")


@contextmanager
def barrier(lab: Lab, point: str, *, rollback: bool = False) -> Iterator[sa.Connection]:
    """AFTER ROW triggers hold a write that has passed its SQL qualification."""
    assert str(lab.engine.url.database).startswith("multirag_test_")
    target = {
        "all": f"INSERT OR UPDATE ON {_RECEIPTS}",
        "reservation": f"INSERT ON {_RECEIPTS}",
        "received": f"UPDATE OF accepted_at ON {_RECEIPTS}",
        "seal": f"UPDATE OF closed_at ON {_RECEIPTS}",
        "event": "INSERT ON usr_ai.t_ai_run_events",
        "ready": "INSERT ON usr_ai.t_ai_run_outbox",
        "checkpoint": "INSERT ON usr_ai.t_ai_run_interactions",
        "scope": "INSERT ON usr_ai.t_ai_canvas_run_scopes",
    }[point]
    table = target.split(" ON ")[1]
    fail = "RAISE EXCEPTION 'controlled rollback';" if rollback else ""
    with lab.engine.begin() as db:
        db.exec_driver_sql(f"""CREATE FUNCTION {_TRIGGER}() RETURNS trigger LANGUAGE plpgsql AS $$
           BEGIN PERFORM pg_advisory_xact_lock({_LOCK}); {fail} RETURN NEW; END $$""")
        db.exec_driver_sql(f"CREATE TRIGGER {_TRIGGER} AFTER {target} FOR EACH ROW EXECUTE FUNCTION {_TRIGGER}()")
    try:
        with lab.engine.connect() as db:
            db.execute(sa.text(f"SELECT pg_advisory_xact_lock({_LOCK})"))
            yield db
    finally:
        with lab.engine.begin() as db:
            db.exec_driver_sql(f"DROP TRIGGER {_TRIGGER} ON {table}")
            db.exec_driver_sql(f"DROP FUNCTION {_TRIGGER}()")
