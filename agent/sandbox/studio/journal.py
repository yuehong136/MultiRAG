"""Single-host provider receipts. Run v2 owns the transitions. No persisted scripts or source pixels."""

import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterator, Literal, Self

from pydantic import Field, model_validator

from agent.sandbox.studio.protocol import PREVIEW_SECONDS, RETENTION, Approval, Artifact, Environment, ProviderError
from api.media.studio_protocol import Strict
from api.run_platform import RunEventEnvelope, RunProjection, RunStatus, apply_run_event

Failure = Literal["invalid_output", "failed", "timeout", "interrupted"]


class Receipt(Strict):
    approval: Approval
    environment: Environment
    events: list[RunEventEnvelope] = Field(min_length=1, max_length=8)
    artifact: Artifact | None = None
    failure: Failure | None = None
    expires: int

    def projection(self) -> RunProjection:
        state: RunProjection | None = None
        for event in self.events:
            state = apply_run_event(state, event)
        if state is None:
            raise ValueError("Missing receipt")
        return state

    @model_validator(mode="after")
    def consistent(self) -> Self:
        state = self.projection()
        auth = self.approval
        if (state.run_id, state.thread_id, state.turn_id) != (auth.run_id, auth.scope, auth.proof()):
            raise ValueError("Incorrect receipt owner")
        if self.environment.fingerprint() != auth.case.environment:
            raise ValueError("Incorrect environment")
        if state.lifecycle.status == RunStatus.COMPLETED and [e.type for e in self.events[:-1]] != ["run.accepted", "run.queued", "run.started", "artifact.checking"]:
            raise ValueError("Missing artifact verification")
        if (state.lifecycle.status == RunStatus.COMPLETED) != bool(self.artifact):
            raise ValueError("Unverified output")
        if (state.lifecycle.status in (RunStatus.INTERRUPTED, RunStatus.FAILED)) != bool(self.failure):
            raise ValueError("Incorrect outcome")
        return self

    @staticmethod
    def event(auth: Approval, seq: int, kind: str) -> RunEventEnvelope:
        return RunEventEnvelope(v=2, run_id=auth.run_id, thread_id=auth.scope, turn_id=auth.proof(), seq=seq, event_id=secrets.token_hex(16), created_at=datetime.now(UTC), type=kind, data={})

    @classmethod
    def accept(cls, auth: Approval, env: Environment) -> Self:
        return cls(approval=auth, environment=env, expires=int(time.time()) + RETENTION, events=[cls.event(auth, 1, "run.accepted"), cls.event(auth, 2, "run.queued")])

    def next(self, event: str, *, failure: Failure | None = None, artifact: Artifact | None = None) -> Self:
        events = [*self.events, self.event(self.approval, len(self.events) + 1, event)]
        return type(self)(approval=self.approval, environment=self.environment, expires=self.expires, events=events, failure=failure, artifact=artifact)


class Journal:
    """Called in worker threads. Each change has a CAS and a single durable commit."""

    def __init__(self, root: Path) -> None:
        self.path = root / "receipts.sqlite3"
        with self.write() as db:
            db.execute("CREATE TABLE IF NOT EXISTS registry (id INTEGER PRIMARY KEY, identity TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO registry VALUES (1,?)", (secrets.token_hex(16),))
            self.identity: str = db.execute("SELECT identity FROM registry WHERE id=1").fetchone()[0]
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                scope TEXT NOT NULL, id TEXT NOT NULL, seq INTEGER NOT NULL, live INTEGER NOT NULL,
                expires INTEGER NOT NULL, body TEXT, PRIMARY KEY(scope,id)
            )""")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS single_job ON jobs(live) WHERE live=1")
            db.execute("CREATE INDEX IF NOT EXISTS recent ON jobs(expires) WHERE body IS NOT NULL")
            db.execute("CREATE TABLE IF NOT EXISTS media(scope TEXT,id TEXT, data BLOB NOT NULL, PRIMARY KEY(scope,id))")
            for (body,) in db.execute("SELECT body FROM jobs WHERE live=1").fetchall():
                prev = Receipt.model_validate_json(body)
                if prev.projection().lifecycle.status == RunStatus.QUEUED:
                    self._replace(db, prev.next("run.cancelled"))
                else:
                    self._replace(db, prev.next("run.interrupted", failure="interrupted"))
        self.expire()

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db

    def expire(self) -> None:
        with self.write() as db:
            now = int(time.time())
            # Keep only opaque operation keys after expiry. Reusing a key can never launch another container.
            expired = "SELECT scope,id FROM jobs WHERE live=0 AND expires<=? AND body IS NOT NULL"
            db.execute(f"DELETE FROM media WHERE (scope,id) IN ({expired})", (now,))
            db.execute("UPDATE jobs SET body=NULL WHERE live=0 AND expires<=? AND body IS NOT NULL", (now,))

    def claim(self, auth: Approval, environment: Environment) -> tuple[Receipt, bool]:
        with self.write() as db:
            now = int(time.time())
            prior = db.execute("SELECT body,expires FROM jobs WHERE scope=? AND id=?", (auth.scope, auth.run_id)).fetchone()
            if prior:
                if prior[0] is None or prior[1] <= now:
                    raise ProviderError(410)
                old = Receipt.model_validate_json(prior[0])
                if old.approval != auth:
                    raise ProviderError(409)
                return old, False
            if auth.case.environment != environment.fingerprint() or not now < auth.expires <= now + PREVIEW_SECONDS:
                raise ProviderError(409)
            if db.execute("SELECT 1 FROM jobs WHERE live=1").fetchone() or db.execute("SELECT COUNT(*) FROM jobs WHERE expires>? AND body IS NOT NULL", (now,)).fetchone()[0] >= 32:
                raise ProviderError(429)
            job = Receipt.accept(auth, environment)
            db.execute("INSERT INTO jobs VALUES (?,?,2,1,?,?)", (auth.scope, auth.run_id, job.expires, job.model_dump_json()))
            return job, True

    def _replace(self, db: sqlite3.Connection, job: Receipt) -> None:
        seq = len(job.events)
        auth = job.approval
        result = db.execute(
            "UPDATE jobs SET seq=?,live=?,body=? WHERE scope=? AND id=? AND seq=? AND live=1 AND json_extract(body,'$.events[#-1].event_id')=?",
            (seq, int(not job.projection().terminal), job.model_dump_json(), auth.scope, auth.run_id, seq - 1, job.events[-2].event_id),
        )
        if result.rowcount != 1:
            raise ProviderError(409)

    def save(self, job: Receipt, content: bytes | None = None) -> None:
        if (Artifact.of(content) if content else None) != job.artifact:
            raise ProviderError(409)
        with self.write() as db:
            self._replace(db, job)
            if content:
                db.execute("INSERT INTO media VALUES (?,?,?)", (job.approval.scope, job.approval.run_id, content))

    def recent(self, scope: str) -> list[Receipt]:
        with closing(sqlite3.connect(self.path)) as db:
            return [
                Receipt.model_validate_json(row[0])
                for row in db.execute("SELECT body FROM jobs WHERE scope=? AND body IS NOT NULL AND expires>? ORDER BY rowid DESC LIMIT 12", (scope, int(time.time())))
            ]

    def get(self, scope: str, rid: str) -> Receipt:
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT body,expires FROM jobs WHERE scope=? AND id=?", (scope, rid)).fetchone()
        if row is None:
            raise ProviderError(404)
        if row[0] is None or row[1] <= int(time.time()):
            raise ProviderError(410)
        return Receipt.model_validate_json(row[0])

    def content(self, job: Receipt) -> bytes:
        if not job.artifact or job.expires <= int(time.time()):
            raise ProviderError(409)
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT data FROM media WHERE scope=? AND id=?", (job.approval.scope, job.approval.run_id)).fetchone()
        if not row or not isinstance(row[0], bytes) or Artifact.of(row[0]) != job.artifact:
            raise ProviderError(410)
        return row[0]
