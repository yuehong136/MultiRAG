"""Add the private record of model turns, commands, permits, sends and receipts."""

import sqlalchemy as sa
from alembic import op

revision = "2d8f61b7a3c5"
down_revision = "9b4e27d1c6f3"
branch_labels = None
depends_on = None


_TABLES = {
    "t_ai_run_turns": """
        run_id VARCHAR(32) NOT NULL, step BIGINT NOT NULL, node_id VARCHAR(128) NOT NULL, turn INTEGER NOT NULL,
        tenant_id VARCHAR(32) NOT NULL, document TEXT NOT NULL, digest VARCHAR(64) NOT NULL, saved_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (run_id, step, node_id, turn),
        CONSTRAINT fk_run_turn FOREIGN KEY (tenant_id, run_id) REFERENCES {schema}.t_ai_runs (tenant_id, id),
        CONSTRAINT ck_run_turn_position CHECK (step >= 1 AND turn >= 0)
    """,
    "t_ai_run_commands": """
        id VARCHAR(32) PRIMARY KEY, tenant_id VARCHAR(32) NOT NULL, run_id VARCHAR(32) NOT NULL,
        account_ref VARCHAR(128) NOT NULL, operation VARCHAR(128) NOT NULL, business_key VARCHAR(64) NOT NULL,
        args_digest VARCHAR(64) NOT NULL, policy_revision VARCHAR(64) NOT NULL, approval_ref VARCHAR(64),
        state VARCHAR(16) NOT NULL, created_at TIMESTAMPTZ NOT NULL, settled_at TIMESTAMPTZ,
        CONSTRAINT fk_run_command FOREIGN KEY (tenant_id, run_id) REFERENCES {schema}.t_ai_runs (tenant_id, id),
        CONSTRAINT ck_run_command_state CHECK (state IN ('open','applied','not_applied','withdrawn','unknown','conflict')),
        CONSTRAINT ck_run_command_settled CHECK ((state = 'open') = (settled_at IS NULL))
    """,
    "t_ai_run_tool_calls": """
        run_id VARCHAR(32) NOT NULL, step BIGINT NOT NULL, node_id VARCHAR(128) NOT NULL, turn INTEGER NOT NULL, slot INTEGER NOT NULL,
        tenant_id VARCHAR(32) NOT NULL, tool TEXT, args_digest VARCHAR(64) NOT NULL, command_id VARCHAR(32), role VARCHAR(16),
        document TEXT, digest VARCHAR(64), saved_at TIMESTAMPTZ,
        PRIMARY KEY (run_id, step, node_id, turn, slot),
        CONSTRAINT fk_run_tool_call FOREIGN KEY (tenant_id, run_id) REFERENCES {schema}.t_ai_runs (tenant_id, id),
        CONSTRAINT fk_run_tool_call_command FOREIGN KEY (command_id) REFERENCES {schema}.t_ai_run_commands (id),
        CONSTRAINT ck_run_tool_call_role CHECK (slot >= 0 AND (command_id IS NULL) = (role IS NULL) AND (role IS NULL OR role IN ('issuer','observer'))),
        CONSTRAINT ck_run_tool_call_result CHECK ((document IS NULL) = (digest IS NULL) AND (document IS NULL OR saved_at IS NOT NULL))
    """,
    "t_ai_run_permits": """
        id VARCHAR(32) PRIMARY KEY, command_id VARCHAR(32) NOT NULL, fence BIGINT NOT NULL, args_digest VARCHAR(64) NOT NULL,
        policy_revision VARCHAR(64) NOT NULL, approval_ref VARCHAR(64), issued_at TIMESTAMPTZ NOT NULL, send_before TIMESTAMPTZ NOT NULL,
        CONSTRAINT fk_run_permit_command FOREIGN KEY (command_id) REFERENCES {schema}.t_ai_run_commands (id),
        CONSTRAINT uq_run_permit_command UNIQUE (command_id),
        CONSTRAINT ck_run_permit CHECK (fence > 0 AND send_before > issued_at)
    """,
    "t_ai_run_sends": """
        permit_id VARCHAR(32) NOT NULL, attempt INTEGER NOT NULL, fence BIGINT NOT NULL,
        started_at TIMESTAMPTZ NOT NULL, ended_at TIMESTAMPTZ, outcome VARCHAR(16),
        PRIMARY KEY (permit_id, attempt),
        CONSTRAINT fk_run_send_permit FOREIGN KEY (permit_id) REFERENCES {schema}.t_ai_run_permits (id),
        CONSTRAINT ck_run_send_attempt CHECK (attempt BETWEEN 1 AND 3 AND fence > 0),
        CONSTRAINT ck_run_send_outcome CHECK ((outcome IS NULL) = (ended_at IS NULL) AND (outcome IS NULL OR outcome IN ('applied','refused','not_sent','unknown')))
    """,
    "t_ai_run_receipts": """
        command_id VARCHAR(32) NOT NULL, source VARCHAR(16) NOT NULL, proof_digest VARCHAR(64) NOT NULL,
        verdict VARCHAR(16) NOT NULL, reference VARCHAR(256), observed_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (command_id, source, proof_digest),
        CONSTRAINT fk_run_receipt_command FOREIGN KEY (command_id) REFERENCES {schema}.t_ai_run_commands (id),
        CONSTRAINT ck_run_receipt_verdict CHECK (source IN ('response','lookup') AND verdict IN ('applied','not_applied'))
    """,
}
_INDEXES = {
    "t_ai_run_commands": (
        "CREATE UNIQUE INDEX uq_run_command_key ON {schema}.t_ai_run_commands (account_ref, operation, business_key) WHERE state NOT IN ('not_applied','withdrawn')",
        "CREATE INDEX ix_run_command_run ON {schema}.t_ai_run_commands (run_id)",
    ),
    "t_ai_run_tool_calls": ("CREATE INDEX ix_run_tool_call_command ON {schema}.t_ai_run_tool_calls (command_id) WHERE command_id IS NOT NULL",),
}


def _create(db: sa.Connection, names: set[str], *, temporary: bool = False) -> None:
    schema, prefix = ("pg_temp", "CREATE TEMP TABLE") if temporary else ("usr_ai", "CREATE TABLE")
    if temporary:
        # A temporary table can only reference another one. Keep the real column positions.
        db.exec_driver_sql("CREATE TEMP TABLE t_ai_runs (id VARCHAR(32), tenant_id VARCHAR(32), UNIQUE (tenant_id, id))")
    for table, ddl in _TABLES.items():
        if table in names:
            db.exec_driver_sql(f"{prefix} {schema}.{table} ({ddl.format(schema=schema)})")
            for index in _INDEXES.get(table, ()):
                db.exec_driver_sql(index.format(schema=schema))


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
                    raise RuntimeError(f"Incompatible Run command {kind} on {table}")
        probe.rollback()
    return present


def upgrade() -> None:
    db = op.get_bind()
    present = _lock_and_validate(db)
    _create(db, _TABLES.keys() - present)


def downgrade() -> None:
    db = op.get_bind()
    if _lock_and_validate(db) != set(_TABLES):
        raise RuntimeError("Missing Run command table")
    if any(db.scalar(sa.text(f"SELECT EXISTS(SELECT 1 FROM usr_ai.{table})")) for table in _TABLES):
        raise RuntimeError("Cannot discard Run turns or commands")
    for table in reversed(_TABLES):
        op.drop_table(table, schema="usr_ai")
