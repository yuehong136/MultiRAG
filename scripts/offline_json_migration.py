"""Scoped PostgreSQL JSON upgrades with reviewed digests, private backups and verified rollback."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

Row = dict[str, Any]
Database = psycopg.Connection[Row]


class Blocked(ValueError):
    """A safe, non-sensitive reason why the requested upgrade cannot run."""


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class Change:
    table: str
    key: str
    version: str
    original: str
    replacement: str

    def reverse(self, version: str) -> Change:
        return Change(self.table, self.key, version, self.replacement, self.original)


@dataclass
class Plan:
    target: Row
    changes: list[Change] = field(default_factory=list)
    blocked: list[Row] = field(default_factory=list)
    retained: list[Row] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    dependencies: list[str] = field(default_factory=list)

    def record(self, table: str, key: str, reason: str, *, retained: bool = False) -> None:
        (self.retained if retained else self.blocked).append({"table": table, "row": digest(key)[:16], "reason": reason})

    def report(self) -> Row:
        return {
            "target": self.target,
            "digest": digest(asdict(self)),
            "examined": self.counts,
            "changes": [{"table": item.table, "row": digest(item.key)[:16], "before": digest(item.original), "after": digest(item.replacement)} for item in self.changes],
            "blocked": self.blocked,
            "retained": self.retained,
        }


def _target(db: Database, database: str, schema: str, tenant: str, migration: str | None) -> Row:
    if not tenant.strip() or not database.strip() or schema not in {"usr_ai", "public"}:
        raise Blocked("explicit database, schema and tenant required")
    identity = db.execute(
        "SELECT current_database() AS db, oid::text AS oid, current_setting('server_version_num') AS server, inet_server_addr()::text AS host, inet_server_port() AS port FROM pg_catalog.pg_database WHERE datname=current_database()"
    ).fetchone()
    if not identity or identity["db"] != database:
        raise Blocked("database mismatch")
    db.execute(sql.SQL("SET LOCAL search_path TO pg_catalog, {}").format(sql.Identifier(schema)))
    db.execute("SET LOCAL lock_timeout='5s'")
    return {**({"migration": migration} if migration else {}), "database": digest(identity), "schema": schema, "tenant": digest(tenant), "server": identity["server"]}


def _apply(db: Database, change: Change, columns: Mapping[str, str]) -> Change:
    if change.table not in columns:
        raise Blocked("unsupported backup table")
    column = sql.Identifier(columns[change.table])
    statement = sql.SQL("""UPDATE {table} SET {col}=%s::jsonb,
        update_time=greatest(coalesce(update_time,0)+1,(extract(epoch FROM clock_timestamp())*1000)::bigint),
        update_date=clock_timestamp() AT TIME ZONE 'UTC'
        WHERE id=%s AND xmin::text=%s AND {col}::text=%s
        RETURNING xmin::text AS version,{col}::text AS body""").format(table=sql.Identifier(change.table), col=column)
    row = db.execute(statement, (change.replacement, change.key, change.version, change.original)).fetchone()
    if not row or row["body"] != change.replacement:
        raise Blocked("concurrent edit, no rows committed")
    return change.reverse(row["version"])


def _backup(path: Path, target: Row, changes: list[Change]) -> str:
    parent = path.parent.stat()
    if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
        raise Blocked("a private backup directory is required")
    record = {"format": 1, "target": target, "changes": [asdict(c) for c in changes]}
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
        json.dump(record, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return digest(record)


def _restore(path: Path, target: Row, expected_digest: str) -> list[Change]:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Blocked("backup must be a private file")
        record = json.load(stream)
    if digest(record) != expected_digest or record.get("target") != target or record.get("format") != 1:
        raise Blocked("backup identity or digest mismatch")
    return [Change(**row) for row in record["changes"]]


def run_migration(
    database: str,
    tenant: str,
    *,
    dsn_variable: str,
    columns: Mapping[str, str],
    inventory: Callable[[Database, Row, str, bool], Plan],
    migration: str | None = None,
    schema: str = "usr_ai",
    apply: str | None = None,
    rollback: str | None = None,
    backup: Path | None = None,
    writers_stopped: bool = False,
) -> Row:
    dsn = os.environ.get(dsn_variable)
    if not dsn:
        raise Blocked("explicit migration connection required")
    writing = apply is not None or rollback is not None
    if writing and (not writers_stopped or backup is None or (apply is not None and rollback is not None)):
        raise Blocked("confirm offline writers and specify exactly one operation and a backup")
    with psycopg.connect(dsn, row_factory=dict_row) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE" if writing else "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        target = _target(db, database, schema, tenant, migration)
        plan = inventory(db, target, tenant, writing)
        report = plan.report()
        if not writing or backup is None:
            return report
        if plan.blocked:
            raise Blocked("resolve ambiguous settings and active tasks before applying")
        if rollback is not None:
            changes = _restore(backup, target, rollback)
        elif apply != report["digest"] or not plan.changes:
            raise Blocked("empty or stale plan")
        else:
            changes = plan.changes
        reverse = [_apply(db, change, columns) for change in changes]
        if not rollback:
            report["rollback_digest"] = _backup(backup, target, reverse)
    # Commit has returned. Open an independent connection before reporting success.
    with psycopg.connect(dsn, row_factory=dict_row) as reader:
        reader.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if _target(reader, database, schema, tenant, migration) != target:
            raise Blocked("committed; readback target mismatch")
        for expected in reverse:
            statement = sql.SQL("SELECT xmin::text AS version,{}::text AS body FROM {} WHERE id=%s").format(sql.Identifier(columns[expected.table]), sql.Identifier(expected.table))
            row = reader.execute(statement, (expected.key,)).fetchone()
            if not row or row["body"] != expected.original or row["version"] != expected.version:
                raise Blocked("committed; readback changed, inspect the backup")
    report["operation"] = "rollback" if rollback else "apply"
    report["verified"] = len(reverse)
    return report


def command(description: str | None, run: Callable[..., Row]) -> int:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--database", required=True)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--schema", choices=("usr_ai", "public"), default="usr_ai")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", metavar="PLAN_DIGEST")
    mode.add_argument("--rollback", metavar="BACKUP_DIGEST")
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--writers-stopped", action="store_true")
    args = parser.parse_args()
    try:
        report = run(**vars(args))
    except Blocked as error:
        parser.exit(2, str(error) + "\n")
    except (OSError, psycopg.Error, ValueError, TypeError, KeyError) as error:
        parser.exit(2, f"{type(error).__name__}. Inspect the database and backup before retrying.\n")
    print(json.dumps(report, sort_keys=True))
    return 2 if report["blocked"] else 0
