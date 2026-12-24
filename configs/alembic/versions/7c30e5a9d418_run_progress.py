"""Add the private progress of a Run and the finished nodes of its current step."""

import sqlalchemy as sa
from alembic import op

revision = "7c30e5a9d418"
down_revision = "1adf052be406"
branch_labels = None
depends_on = None


# Frozen in FK creation order. The same definitions also build an isolated
# reference schema when an earlier model-first startup already created tables.
_TABLES = {
    "t_ai_run_progress": """
        run_id VARCHAR(32) PRIMARY KEY, tenant_id VARCHAR(32) NOT NULL, step BIGINT NOT NULL, graph_digest VARCHAR(64) NOT NULL,
        document TEXT, digest VARCHAR(64), submission_id VARCHAR(32), event_seq BIGINT NOT NULL, saved_at TIMESTAMPTZ NOT NULL,
        CONSTRAINT fk_run_progress FOREIGN KEY (tenant_id, run_id) REFERENCES {runs} (tenant_id, id),
        CONSTRAINT uq_run_progress_step UNIQUE (run_id, step),
        CONSTRAINT ck_run_progress_step CHECK (step >= 0 AND event_seq >= 1
            AND (step = 0) = (document IS NULL) AND (document IS NULL) = (digest IS NULL))
    """,
    "t_ai_run_node_results": """
        run_id VARCHAR(32) NOT NULL, step BIGINT NOT NULL, node_id VARCHAR(128) NOT NULL,
        document TEXT NOT NULL, digest VARCHAR(64) NOT NULL, saved_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (run_id, step, node_id),
        CONSTRAINT fk_run_node_result FOREIGN KEY (run_id, step) REFERENCES {schema}.t_ai_run_progress (run_id, step)
    """,
}


def _create(db: sa.Connection, names: set[str], *, temporary: bool = False) -> None:
    schema, prefix, runs = ("pg_temp", "CREATE TEMP TABLE", "pg_temp.t_ai_runs") if temporary else ("usr_ai", "CREATE TABLE", "usr_ai.t_ai_runs")
    if temporary:
        # A temporary table can only reference another one. Keep the real column positions.
        db.exec_driver_sql("CREATE TEMP TABLE t_ai_runs (id VARCHAR(32), tenant_id VARCHAR(32), UNIQUE (tenant_id, id))")
    for table, ddl in _TABLES.items():
        if table in names:
            db.exec_driver_sql(f"{prefix} {schema}.{table} ({ddl.format(schema=schema, runs=runs)})")


# Compare the server's own expression trees, including casts in partial
# predicates and CHECKs. Schema-local foreign keys use relation/column names
# and positions, never OIDs of the temporary relations themselves.
_SHAPE = {
    "columns": sa.text("""
        SELECT c.relkind, c.relpersistence = 'u', c.relispartition, c.relrowsecurity, a.attnum, a.attname,
               a.atttypid, a.atttypmod, a.attndims, a.attcollation, a.attnotnull, a.attidentity, a.attgenerated, a.atthasdef
          FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
         WHERE a.attrelid = CAST(:table AS regclass) AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum
    """),
    "constraints": sa.text("""
        SELECT c.conname, c.contype, c.convalidated, c.condeferrable, c.condeferred, c.connoinherit, c.conkey,
               c.confkey, c.confupdtype, c.confdeltype, c.confmatchtype, target.relname, target.relnamespace = c.connamespace,
               pg_catalog.pg_get_expr(c.conbin, c.conrelid), to_jsonb(c)->>'conenforced'
          FROM pg_catalog.pg_constraint c LEFT JOIN pg_catalog.pg_class target ON c.confrelid = target.oid
         WHERE c.conrelid = CAST(:table AS regclass) ORDER BY c.conname
    """),
    "indexes": sa.text("""
        SELECT c.relname, c.relam, i.indkey, i.indnkeyatts, i.indclass, i.indcollation, i.indoption,
               i.indisunique, i.indisprimary, i.indisvalid, i.indisready, i.indislive, i.indimmediate,
               pg_catalog.pg_get_expr(i.indpred, i.indrelid), pg_catalog.pg_get_expr(i.indexprs, i.indrelid),
               to_jsonb(i)->>'indnullsnotdistinct'
          FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class c ON i.indexrelid = c.oid
         WHERE i.indrelid = CAST(:table AS regclass) ORDER BY c.relname
    """),
}


def _lock_and_validate(db: sa.Connection) -> set[str]:
    present = set(sa.inspect(db).get_table_names(schema="usr_ai")).intersection(_TABLES)
    if not present:
        return present
    # Follow the runtime order. A write in flight must finish before we decide.
    tables = ", ".join(f"usr_ai.{table}" for table in ("t_ai_runs", *_TABLES) if table == "t_ai_runs" or table in present)
    db.exec_driver_sql(f"LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE")
    with db.begin_nested() as probe:
        _create(db, set(_TABLES), temporary=True)
        for table in sorted(present):
            for kind, query in _SHAPE.items():
                reference = db.execute(query, {"table": f"pg_temp.{table}"}).all()
                if db.execute(query, {"table": f"usr_ai.{table}"}).all() != reference:
                    raise RuntimeError(f"Incompatible Run progress {kind} on {table}")
        probe.rollback()
    return present


def upgrade() -> None:
    db = op.get_bind()
    present = _lock_and_validate(db)
    _create(db, _TABLES.keys() - present)


def downgrade() -> None:
    db = op.get_bind()
    if _lock_and_validate(db) != set(_TABLES):
        raise RuntimeError("Incomplete Run progress tables")
    if any(db.scalar(sa.text(f"SELECT EXISTS(SELECT 1 FROM usr_ai.{table})")) for table in _TABLES):
        raise RuntimeError("Cannot discard Run progress")
    for table in reversed(_TABLES):
        op.drop_table(table, schema="usr_ai")
