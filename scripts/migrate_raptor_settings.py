"""Inspect an offline tenant and upgrade reviewed RAPTOR settings.

No database defaults are read. See docs/database-migration.md for the
review, apply, and rollback protocol.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from psycopg import sql
from pydantic import ValidationError

from common.raptor_config import RETIRED_RAPTOR_FIELDS, ParserRaptorSettings, TreeRaptorSettings
from scripts.offline_json_migration import Blocked, Change, Database, Plan, Row, command, digest, run_migration

GROUP = "t_ai_compilation_template_groups"
DATASET = "t_ai_knowledgebases"
DOCUMENT = "t_ai_documents"
TASK = "t_ai_tasks"
COLUMNS = {GROUP: "templates", DATASET: "parser_config", DOCUMENT: "parser_config"}
DSN = "MULTIRAG_RAPTOR_MIGRATION_DSN"


def _check_parser(config: Any) -> None:
    if not isinstance(config, dict):
        raise Blocked("unreadable parser configuration")
    if "raptor" not in config:
        return
    try:
        ParserRaptorSettings.from_stored(config["raptor"])
    except ValueError as exc:
        raise Blocked("reselect parser RAPTOR options and rebuild summaries") from exc


def _parser_changes(db: Database, original: str) -> str:
    """Promote only the known extension field, without rewriting unrelated JSON."""
    config = json.loads(original)
    options = config.get("raptor") if isinstance(config, dict) else None
    if not isinstance(options, dict):
        _check_parser(config)
        return original
    promote = "ext" in options
    if promote:
        ext = options["ext"]
        if not isinstance(ext, dict) or set(ext) - {"clustering_threshold"}:
            raise Blocked("review unknown RAPTOR extensions")
    budget = options.get("max_token")
    raise_budget = type(budget) is int and 0 <= budget < 512
    if not promote and not raise_budget:
        _check_parser(config)
        return original
    # Compare and copy the original jsonb values in PostgreSQL. A Python
    # float round trip can discard precision or mask a threshold conflict.
    result = db.execute(
        """
        WITH source AS (SELECT %s::jsonb AS body),
        options AS (SELECT body, body->'raptor' AS opts FROM source)
        SELECT jsonb_set(body,'{raptor}',(opts - 'ext')
                    || coalesce(opts->'ext','{}'::jsonb)
                    || CASE WHEN %s THEN '{"max_token":512}'::jsonb ELSE '{}'::jsonb END)::text AS body,
               (opts ? 'clustering_threshold' AND (opts->'ext') ? 'clustering_threshold'
                  AND opts->'clustering_threshold' IS DISTINCT FROM opts#>'{ext,clustering_threshold}') AS conflict
          FROM options
        """,
        (original, raise_budget),
    ).fetchone()
    if not result or result["conflict"]:
        raise Blocked("review conflicting RAPTOR thresholds")
    changed = str(result["body"])
    _check_parser(json.loads(changed))
    return changed


def _template_changes(db: Database, original: str) -> str:
    templates = json.loads(original)
    if not isinstance(templates, list):
        raise Blocked("unreadable compilation group")
    value = original
    for index, template in enumerate(templates):
        if not isinstance(template, dict):
            raise Blocked("unreadable compilation template")
        if template.get("kind") != "tree":
            continue
        cfg = template.get("config")
        if not isinstance(cfg, dict) or not isinstance(cfg.get("raptor", {}), dict):
            raise Blocked("unreadable tree configuration")
        options = cfg.get("raptor", {})
        retired = RETIRED_RAPTOR_FIELDS.intersection(options)
        if not retired:
            try:
                TreeRaptorSettings.model_validate(options)
            except ValidationError as exc:
                raise Blocked("review saved tree options") from exc
            continue
        order = options.get("tree_order")
        if retired != {"tree_order"} or type(order) is not int or order not in {2, 4, 5, 10} or {"clustering_threshold", "clustering_ratio"}.intersection(options):
            raise Blocked("reselect non-equivalent or conflicting tree controls")
        new_fields = {"clustering_threshold": 1 / order, "clustering_ratio": 1}
        try:
            TreeRaptorSettings.model_validate({**{k: v for k, v in options.items() if k != "tree_order"}, **new_fields})
        except ValidationError as exc:
            raise Blocked("review saved summary length, prompt and tree fields") from exc
        # Edit only the reviewed keys in PostgreSQL. A JSON round trip via
        # Python could round unrelated arbitrary-precision numeric settings.
        path = [str(index), "config", "raptor"]
        result = db.execute(
            "SELECT jsonb_set(%s::jsonb,%s::text[],((%s::jsonb #> %s::text[]) - 'tree_order') || %s::jsonb)::text AS body",
            (value, path, value, path, json.dumps(new_fields)),
        ).fetchone()
        if not result or result["body"] == value:
            raise Blocked("invalid tree JSON path")
        value = result["body"]
    return value


def _inventory(db: Database, target: Row, tenant: str, lock: bool) -> Plan:
    plan = Plan(target)
    tables = {r["table_name"] for r in db.execute("SELECT table_name FROM information_schema.tables WHERE table_schema=%s", (target["schema"],))}
    if not {GROUP, DATASET, DOCUMENT, TASK}.issubset(tables):
        raise Blocked("incomplete schema or missing read permissions")

    def read(table: str, query: sql.SQL, params: tuple[Any, ...]) -> list[Row]:
        records = db.execute(query + sql.SQL(" ORDER BY id") + sql.SQL(" FOR UPDATE" if lock else ""), params).fetchall()
        plan.counts[table] = len(records)
        plan.dependencies.append(digest(records))
        return records

    datasets = read(DATASET, sql.SQL("SELECT id,xmin::text,parser_config::text AS body,raptor_task_id FROM t_ai_knowledgebases WHERE tenant_id=%s"), (tenant,))
    ids = [r["id"] for r in datasets]
    pointers = [r["raptor_task_id"] for r in datasets if r["raptor_task_id"]]
    documents = read(DOCUMENT, sql.SQL("SELECT id,xmin::text,parser_config::text AS body,run FROM t_ai_documents WHERE kb_id=ANY(%s)"), (ids,))
    for table, records in ((DATASET, datasets), (DOCUMENT, documents)):
        for r in records:
            if r.get("run") == "1":
                plan.record(table, r["id"], "active ingestion")
            try:
                changed = _parser_changes(db, r["body"] or "null")
            except Blocked as exc:
                plan.record(table, r["id"], str(exc))
            else:
                if changed != r["body"]:
                    plan.changes.append(Change(table, r["id"], r["xmin"], r["body"], changed))
    for r in read(GROUP, sql.SQL("SELECT id,xmin::text,templates::text AS body FROM t_ai_compilation_template_groups WHERE tenant_id=%s"), (tenant,)):
        try:
            changed = _template_changes(db, r["body"] or "null")
        except Blocked as exc:
            plan.record(GROUP, r["id"], str(exc))
        else:
            if changed != r["body"]:
                plan.changes.append(Change(GROUP, r["id"], r["xmin"], r["body"], changed))
    # Dataset tasks use a fake document ID. Resolve the exact task binding
    # alongside normal source IDs instead of matching another tenant's job.
    for r in read(TASK, sql.SQL("SELECT id,xmin::text FROM t_ai_tasks WHERE (doc_id=ANY(%s) OR id=ANY(%s)) AND progress>=0 AND progress<1"), (ids + [d["id"] for d in documents], pointers)):
        plan.record(TASK, r["id"], "queued or active task")
    if "ingestion_task" in tables:
        for r in read("ingestion_task", sql.SQL("SELECT id,xmin::text FROM ingestion_task WHERE dataset_id=ANY(%s) AND status IN ('CREATED','RUNNING','STOPPING')"), (ids,)):
            plan.record("ingestion_task", r["id"], "queued or active task")
    return plan


def run(database: str, tenant: str, *, schema: str = "usr_ai", apply: str | None = None, rollback: str | None = None, backup: Path | None = None, writers_stopped: bool = False) -> Row:
    return run_migration(
        database,
        tenant,
        dsn_variable=DSN,
        columns=COLUMNS,
        inventory=_inventory,
        migration="raptor-watershed",
        schema=schema,
        apply=apply,
        rollback=rollback,
        backup=backup,
        writers_stopped=writers_stopped,
    )


def main() -> int:
    return command(__doc__, run)


if __name__ == "__main__":
    raise SystemExit(main())
