"""Inspect or atomically upgrade one offline tenant's compiler selectors.

Run with python -m scripts.migrate_compiler_selectors. See docs/database-migration.md.
The only accepted source of a connection string is an explicit migration variable.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from api.utils.compiler_selector import GROUP_FIELD, SELECTION_FIELDS, compiler_selection

OLD = "compilation_template_group_ids"
CANVAS = "t_ai_user_canvases"
CATALOG = "t_ai_canvas_templates"
HISTORY = "t_ai_user_canvas_version"
GROUP = "t_ai_compilation_template_groups"
DATASET = "t_ai_knowledgebases"
DOCUMENT = "t_ai_documents"
COLUMNS = {CANVAS: "dsl", DATASET: "parser_config", DOCUMENT: "parser_config"}
DSN = "MULTIRAG_COMPILER_MIGRATION_DSN"
Row = dict[str, Any]
Database = psycopg.Connection[Row]
Edit = tuple[list[str], str]


class Blocked(ValueError):
    """A safe, non-sensitive reason why the requested upgrade cannot run."""


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _choice(params: object, path: list[str], groups: set[str], edits: list[Edit]) -> tuple[str, str]:
    if not isinstance(params, dict):
        raise Blocked("invalid compiler parameters")
    if OLD not in params:
        try:
            return compiler_selection(params, required=False)
        except ValueError as exc:
            raise Blocked("invalid or retired selection") from exc
    others = {key: value for key, value in params.items() if key != OLD}
    if SELECTION_FIELDS.intersection(others):
        raise Blocked("mixed compiler selectors")
    try:
        compiler_selection(others, required=False)
    except ValueError as exc:
        raise Blocked("conflicting compiler settings") from exc
    raw = params[OLD]
    ids = [raw] if isinstance(raw, str) else raw
    if not isinstance(ids, list) or not ids or any(not isinstance(value, str) or not value.strip() for value in ids):
        raise Blocked("empty or malformed group selection")
    unique = {value.strip() for value in ids}
    if len(unique) != 1:
        raise Blocked("multiple groups require explicit reselection")
    group = unique.pop()
    if group not in groups:
        raise Blocked("group missing, empty or owned by another tenant")
    edits.append((path, group))
    return GROUP_FIELD, group


def canvas_edits(dsl: object, groups: set[str]) -> tuple[dict[str, bool], list[Edit]]:
    """Return explicit node types and the JSON paths of unambiguous legacy fields."""
    if not isinstance(dsl, dict):
        raise Blocked("unreadable canvas")
    prefix = ["dsl"] if "dsl" in dsl else []
    body = dsl.get("dsl", dsl)
    if not isinstance(body, dict) or not isinstance(body.get("components"), dict):
        raise Blocked("unreadable canvas components")
    if prefix and "components" in dsl:
        raise Blocked("conflicting nested canvas definitions")
    nodes: dict[str, bool] = {}
    edits: list[Edit] = []
    choices: dict[str, tuple[str, str]] = {}
    graph = body.get("graph")
    if graph is not None and (not isinstance(graph, dict) or not isinstance(graph.get("nodes", []), list)):
        raise Blocked("unreadable canvas graph")
    mirrors: dict[str, tuple[int, Row]] = {}
    for index, node in enumerate((graph or {}).get("nodes", [])):
        if not isinstance(node, dict) or not isinstance(key := node.get("id"), str) or key in mirrors:
            raise Blocked("invalid or duplicated graph node")
        data = node.get("data")
        if not isinstance(data, dict):
            raise Blocked("unreadable graph node")
        mirrors[key] = (index, data)
    for key, node in body["components"].items():
        if not isinstance(node, dict) or not isinstance(obj := node.get("obj"), dict) or not isinstance(name := obj.get("component_name"), str):
            raise Blocked("unidentified component")
        nodes[key] = name.strip().casefold() == "compiler"
        if not nodes[key]:
            continue
        if any(isinstance(part, dict) and ((SELECTION_FIELDS | {OLD}).intersection(part)) for part in (obj, node, node.get("params"))):
            raise Blocked("selection outside compiler parameters")
        choice = _choice(obj.get("params", {}), [*prefix, "components", key, "obj", "params"], groups, edits)
        choices[key] = choice
        if key not in mirrors:
            if graph and graph.get("nodes"):
                raise Blocked("missing graph mirror")
            continue
        index, data = mirrors[key]
        if data.get("label", "Compiler") != "Compiler":
            raise Blocked("different graph node type")
        mirror = _choice(data.get("form", {}), [*prefix, "graph", "nodes", str(index), "data", "form"], groups, edits)
        if mirror != choice:
            raise Blocked("runtime and editor selections differ")
    if any(key not in choices and data.get("label") == "Compiler" and isinstance(data.get("form"), dict) and OLD in data["form"] for key, (_, data) in mirrors.items()):
        raise Blocked("unmatched compiler mirror")
    return nodes, edits


def override_edits(config: object, nodes: dict[str, bool], groups: set[str]) -> list[Edit]:
    if not isinstance(config, dict):
        raise Blocked("unreadable parser configuration")
    edits: list[Edit] = []
    for key, params in config.items():
        if not isinstance(params, dict) or OLD not in params:
            continue
        if key not in nodes:
            raise Blocked("unresolved pipeline override")
        if nodes[key]:
            _choice(params, [key], groups, edits)
    return edits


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
        (self.retained if retained else self.blocked).append({"table": table, "row": _digest(key)[:16], "reason": reason})

    def report(self) -> Row:
        return {
            "target": self.target,
            "digest": _digest(asdict(self)),
            "examined": self.counts,
            "changes": [{"table": item.table, "row": _digest(item.key)[:16], "before": _digest(item.original), "after": _digest(item.replacement)} for item in self.changes],
            "blocked": self.blocked,
            "retained": self.retained,
        }


def _rewrite(db: Database, original: str, edits: list[Edit]) -> str:
    # PostgreSQL changes only these paths. Round-tripping through Python
    # would silently round untouched arbitrary-precision JSON numbers.
    value = original
    for path, group in edits:
        updated = db.execute("SELECT jsonb_set(%s::jsonb #- %s::text[],%s::text[],to_jsonb(%s::text))::text AS body", (value, [*path, OLD], [*path, GROUP_FIELD], group)).fetchone()
        if not updated or updated["body"] == value:
            raise Blocked("invalid JSON path")
        value = updated["body"]
    return value


def _target(db: Database, database: str, schema: str, tenant: str) -> Row:
    if not tenant.strip() or not database.strip() or schema not in {"usr_ai", "public"}:
        raise Blocked("explicit database, schema and tenant required")
    identity = db.execute(
        "SELECT current_database() AS db, oid::text AS oid, current_setting('server_version_num') AS server, inet_server_addr()::text AS host, inet_server_port() AS port FROM pg_catalog.pg_database WHERE datname=current_database()"
    ).fetchone()
    if not identity or identity["db"] != database:
        raise Blocked("database mismatch")
    db.execute(sql.SQL("SET LOCAL search_path TO pg_catalog, {}").format(sql.Identifier(schema)))
    db.execute("SET LOCAL lock_timeout='5s'")
    return {"database": _digest(identity), "schema": schema, "tenant": _digest(tenant), "server": identity["server"]}


def _inventory(db: Database, target: Row, tenant: str, *, lock: bool) -> Plan:
    plan = Plan(target)
    suffix = sql.SQL(" FOR UPDATE" if lock else "")
    available = {r["table_name"] for r in db.execute("SELECT table_name FROM information_schema.tables WHERE table_schema=%s", (target["schema"],))}
    required = {CANVAS, CATALOG, HISTORY, GROUP, DATASET, DOCUMENT}
    if not required <= available or not available.intersection({"t_ai_tasks", "ingestion_task"}):
        raise Blocked("incomplete schema or missing read permissions")

    def rows(table: str, query: sql.SQL, values: tuple[Any, ...], *, mutable: bool = True) -> list[Row]:
        records = db.execute(query + sql.SQL(" ORDER BY id") + (suffix if mutable else sql.SQL("")), values).fetchall()
        plan.counts[table] = len(records)
        plan.dependencies.append(_digest(records))
        return records

    groups = set()
    for row in rows(GROUP, sql.SQL("SELECT id, xmin::text, templates::text AS body FROM t_ai_compilation_template_groups WHERE tenant_id=%s"), (tenant,)):
        children = json.loads(row["body"] or "null")
        if (
            isinstance(children, list)
            and children
            and all(isinstance(t, dict) and isinstance(t.get("id"), str) and t["id"].strip() and t.get("kind") and isinstance(t.get("config"), dict) for t in children)
            and len({t["id"] for t in children}) == len(children)
        ):
            groups.add(row["id"])

    def schedule(table: str, row: Row, edits: list[Edit]) -> None:
        if edits:
            plan.changes.append(Change(table, row["id"], row["xmin"], row["body"], _rewrite(db, row["body"], edits)))

    flows: dict[str, dict[str, bool]] = {}
    for row in rows(CANVAS, sql.SQL("SELECT id,xmin::text,dsl::text AS body,release FROM t_ai_user_canvases WHERE user_id=%s AND canvas_category='dataflow_canvas'"), (tenant,)):
        body = row["body"] or "{}"
        if OLD not in body and "compiler" not in body.lower():
            flows[row["id"]] = {}
            continue
        try:
            nodes, edits = canvas_edits(json.loads(body), groups)
            flows[row["id"]] = nodes
            schedule(CANVAS, row, edits)
        except Blocked as exc:
            plan.record(CANVAS, row["id"], str(exc))
    datasets = {}
    for row in rows(DATASET, sql.SQL("SELECT id,xmin::text,parser_config::text AS body,pipeline_id FROM t_ai_knowledgebases WHERE tenant_id=%s"), (tenant,)):
        pipeline = (row["pipeline_id"] or "").strip()
        datasets[row["id"]] = pipeline
        if OLD in (row["body"] or ""):
            try:
                schedule(DATASET, row, override_edits(json.loads(row["body"]), flows.get(pipeline, {}), groups))
            except Blocked as exc:
                plan.record(DATASET, row["id"], str(exc))
    documents = []
    for row in rows(DOCUMENT, sql.SQL("SELECT id,xmin::text,kb_id,parser_config::text AS body,pipeline_id,run FROM t_ai_documents WHERE kb_id=ANY(%s)"), (list(datasets),)):
        documents.append(row["id"])
        pipeline = row["pipeline_id"].strip() if row["pipeline_id"] is not None else datasets[row["kb_id"]]
        if row["run"] == "1" and pipeline in flows:
            plan.record(DOCUMENT, row["id"], "active ingestion")
        if OLD in (row["body"] or ""):
            try:
                schedule(DOCUMENT, row, override_edits(json.loads(row["body"]), flows.get(pipeline, {}), groups))
            except Blocked as exc:
                plan.record(DOCUMENT, row["id"], str(exc))
    for table, query, params in (
        (
            HISTORY,
            sql.SQL(
                "SELECT id,xmin::text,release FROM t_ai_user_canvas_version WHERE user_canvas_id IN (SELECT id FROM t_ai_user_canvases WHERE user_id=%s AND canvas_category='dataflow_canvas') AND strpos(dsl::text,%s)>0"
            ),
            (tenant, OLD),
        ),
        (CATALOG, sql.SQL("SELECT id,xmin::text FROM t_ai_canvas_templates WHERE canvas_category='dataflow_canvas' AND strpos(dsl::text,%s)>0"), (OLD,)),
    ):
        for row in rows(table, query, params, mutable=False):
            reason = "published history" if row.get("release") else "version history" if table == HISTORY else "unowned global catalogue"
            plan.record(table, row["id"], reason + " retained; reselect before reuse", retained=True)
    for table, query, ids in (
        ("t_ai_tasks", sql.SQL("SELECT id,xmin::text FROM t_ai_tasks WHERE doc_id=ANY(%s) AND progress>=0 AND progress<1"), documents + list(datasets)),
        ("ingestion_task", sql.SQL("SELECT id,xmin::text FROM ingestion_task WHERE dataset_id=ANY(%s) AND status IN ('CREATED','RUNNING','STOPPING')"), list(datasets)),
    ):
        if table in available:
            for row in rows(table, query, (ids,), mutable=False):
                plan.record(table, row["id"], "queued or active task")
    return plan


def _apply(db: Database, change: Change) -> Change:
    if change.table not in COLUMNS:
        raise Blocked("unsupported backup table")
    column = sql.Identifier(COLUMNS[change.table])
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
    return _digest(record)


def _restore(path: Path, target: Row, digest: str) -> list[Change]:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Blocked("backup must be a private file")
        record = json.load(stream)
    if _digest(record) != digest or record.get("target") != target or record.get("format") != 1:
        raise Blocked("backup identity or digest mismatch")
    return [Change(**row) for row in record["changes"]]


def run(database: str, tenant: str, *, schema: str = "usr_ai", apply: str | None = None, rollback: str | None = None, backup: Path | None = None, writers_stopped: bool = False) -> Row:
    dsn = os.environ.get(DSN)
    if not dsn:
        raise Blocked("explicit migration connection required")
    writing = apply is not None or rollback is not None
    if writing and (not writers_stopped or backup is None or (apply is not None and rollback is not None)):
        raise Blocked("confirm offline writers and specify exactly one operation and a backup")
    with psycopg.connect(dsn, row_factory=dict_row) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE" if writing else "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        target = _target(db, database, schema, tenant)
        plan = _inventory(db, target, tenant, lock=writing)
        report = plan.report()
        if not writing or backup is None:
            return report
        if plan.blocked:
            raise Blocked("resolve ambiguous selections and active tasks before applying")
        if rollback is not None:
            changes = _restore(backup, target, rollback)
        elif apply != report["digest"] or not plan.changes:
            raise Blocked("empty or stale plan")
        else:
            changes = plan.changes
        reverse = [_apply(db, change) for change in changes]
        if not rollback:
            report["rollback_digest"] = _backup(backup, target, reverse)
    # Commit has returned. Open an independent connection before reporting success.
    with psycopg.connect(dsn, row_factory=dict_row) as reader:
        reader.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if _target(reader, database, schema, tenant) != target:
            raise Blocked("committed; readback target mismatch")
        for expected in reverse:
            statement = sql.SQL("SELECT xmin::text AS version,{}::text AS body FROM {} WHERE id=%s").format(sql.Identifier(COLUMNS[expected.table]), sql.Identifier(expected.table))
            row = reader.execute(statement, (expected.key,)).fetchone()
            if not row or row["body"] != expected.original or row["version"] != expected.version:
                raise Blocked("committed; readback changed, inspect the backup")
    report["operation"] = "rollback" if rollback else "apply"
    report["verified"] = len(reverse)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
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


if __name__ == "__main__":
    raise SystemExit(main())
