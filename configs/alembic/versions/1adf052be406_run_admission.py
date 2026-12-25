"""Add the private PostgreSQL admission ledger. No issuer or run is seeded."""

import sqlalchemy as sa
from alembic import op

revision = "1adf052be406"
down_revision = "b327cd6f8ea4"
branch_labels = None
depends_on = None


# Frozen in FK creation order. The same definitions also build an isolated
# reference schema when an earlier model-first startup already created tables.
_TABLES = {
    "t_ai_run_issuer": """
        id INTEGER PRIMARY KEY, generation VARCHAR(64) NOT NULL,
        open_day DATE NOT NULL, mode VARCHAR(16) NOT NULL, retain_until TIMESTAMPTZ NOT NULL,
        CONSTRAINT ck_run_issuer_singleton CHECK (id = 1 AND mode IN ('open','drain','quarantine'))
    """,
    "t_ai_canvas_run_scopes": """
        id VARCHAR(32) PRIMARY KEY, tenant_id VARCHAR(32) NOT NULL, history_key VARCHAR(128) NOT NULL,
        agent_id VARCHAR(32) NOT NULL, actor_ref VARCHAR(64) NOT NULL, history_revision BIGINT NOT NULL,
        origin JSONB NOT NULL, frozen BOOLEAN NOT NULL,
        CONSTRAINT uq_canvas_run_history UNIQUE (tenant_id, history_key),
        CONSTRAINT uq_canvas_run_scope UNIQUE (tenant_id, id),
        CONSTRAINT ck_canvas_run_history_revision CHECK (history_revision >= 0)
    """,
    "t_ai_runs": """
        id VARCHAR(32) PRIMARY KEY, tenant_id VARCHAR(32) NOT NULL, scope_id VARCHAR(32) NOT NULL,
        turn_id VARCHAR(32) NOT NULL, actor_ref VARCHAR(64) NOT NULL, history_revision BIGINT NOT NULL,
        previous_id VARCHAR(32), target JSONB NOT NULL, graph_digest VARCHAR(64) NOT NULL, payload JSONB,
        status VARCHAR(24) NOT NULL, version BIGINT NOT NULL, last_seq BIGINT NOT NULL, fence BIGINT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL, started_at TIMESTAMPTZ, terminal_at TIMESTAMPTZ,
        cancel_at TIMESTAMPTZ, cancel_cutoff TIMESTAMPTZ, cancel_actor VARCHAR(64), cancel_reason VARCHAR(32),
        CONSTRAINT fk_run_scope FOREIGN KEY (tenant_id, scope_id) REFERENCES {schema}.t_ai_canvas_run_scopes (tenant_id, id),
        CONSTRAINT uq_run_tenant_id UNIQUE (tenant_id, id),
        CONSTRAINT fk_run_previous FOREIGN KEY (tenant_id, previous_id) REFERENCES {schema}.t_ai_runs (tenant_id, id),
        CONSTRAINT ck_run_counters CHECK (version >= 1 AND last_seq >= version AND fence >= 0 AND history_revision >= 0),
        CONSTRAINT ck_run_state CHECK (status IN ('accepted','queued','running','waiting_input','cancel_requested')
                                    OR status IN ('completed','failed','cancelled','interrupted')),
        CONSTRAINT ck_run_terminal CHECK ((status IN ('completed','failed','cancelled','interrupted')) = (terminal_at IS NOT NULL)),
        CONSTRAINT ck_run_intent CHECK (
            (cancel_at IS NULL AND cancel_cutoff IS NULL AND cancel_actor IS NULL AND cancel_reason IS NULL
             AND status NOT IN ('cancel_requested','cancelled'))
            OR (cancel_at IS NOT NULL AND cancel_cutoff IS NOT NULL AND cancel_cutoff >= cancel_at AND cancel_actor IS NOT NULL
                AND cancel_reason IS NOT NULL AND status IN ('cancel_requested','cancelled','completed','failed','interrupted')))
    """,
    "t_ai_run_requests": """
        id VARCHAR(32) PRIMARY KEY, generation VARCHAR(64) NOT NULL, batch DATE NOT NULL,
        reservation_id VARCHAR(32) NOT NULL, tenant_id VARCHAR(32) NOT NULL, actor_ref VARCHAR(64) NOT NULL,
        operation VARCHAR(16) NOT NULL, binding JSONB NOT NULL, origin_digest VARCHAR(64) NOT NULL,
        key_version VARCHAR(32) NOT NULL, key_fp VARCHAR(64) NOT NULL, sealed_key TEXT, canonical_version INTEGER NOT NULL,
        issued_at TIMESTAMPTZ NOT NULL, first_until TIMESTAMPTZ NOT NULL, replay_until TIMESTAMPTZ NOT NULL,
        retain_until TIMESTAMPTZ NOT NULL, hold BOOLEAN NOT NULL, accepted_at TIMESTAMPTZ, closed_at TIMESTAMPTZ,
        request_digest VARCHAR(64), run_id VARCHAR(32),
        CONSTRAINT uq_run_reservation UNIQUE (generation, batch, reservation_id),
        CONSTRAINT fk_run_receipt FOREIGN KEY (tenant_id, run_id) REFERENCES {schema}.t_ai_runs (tenant_id, id),
        CONSTRAINT ck_run_operation CHECK (operation IN ('message','interaction','cancel','retry')),
        CONSTRAINT ck_run_windows CHECK (issued_at < first_until AND first_until < replay_until AND replay_until <= retain_until),
        CONSTRAINT ck_run_receipt CHECK (
            (accepted_at IS NULL AND run_id IS NULL AND request_digest IS NULL)
            OR (accepted_at IS NOT NULL AND issued_at <= accepted_at AND accepted_at < first_until
                AND closed_at IS NULL AND run_id IS NOT NULL AND request_digest IS NOT NULL)),
        CONSTRAINT ck_run_seal CHECK ((sealed_key IS NULL) = (accepted_at IS NOT NULL OR closed_at IS NOT NULL))
    """,
    "t_ai_run_interactions": """
        id VARCHAR(32) PRIMARY KEY, tenant_id VARCHAR(32) NOT NULL, run_id VARCHAR(32) NOT NULL,
        occurrence INTEGER NOT NULL, revision INTEGER NOT NULL, checkpoint JSONB NOT NULL, checkpoint_digest VARCHAR(64) NOT NULL,
        state VARCHAR(16) NOT NULL, created_at TIMESTAMPTZ NOT NULL, expires_at TIMESTAMPTZ NOT NULL,
        submission_id VARCHAR(32), response JSONB, submitted_at TIMESTAMPTZ, applied_at TIMESTAMPTZ,
        CONSTRAINT fk_run_interaction FOREIGN KEY (tenant_id, run_id) REFERENCES {schema}.t_ai_runs (tenant_id, id),
        CONSTRAINT uq_run_interaction_position UNIQUE (run_id, occurrence, revision),
        CONSTRAINT uq_run_interaction_submission UNIQUE (submission_id),
        CONSTRAINT ck_run_interaction_position CHECK (occurrence >= 1 AND revision >= 1 AND expires_at > created_at),
        CONSTRAINT ck_run_interaction_state CHECK (state IN ('open','submitted','cancelled','expired')),
        CONSTRAINT ck_run_interaction_result CHECK ((state = 'submitted') = (submission_id IS NOT NULL)
            AND (state = 'submitted') = (submitted_at IS NOT NULL) AND (applied_at IS NULL OR submitted_at IS NOT NULL))
    """,
    "t_ai_run_events": """
        id VARCHAR(32) PRIMARY KEY, tenant_id VARCHAR(32) NOT NULL, run_id VARCHAR(32) NOT NULL, seq BIGINT NOT NULL,
        kind VARCHAR(48) NOT NULL, created_at TIMESTAMPTZ NOT NULL, data JSONB NOT NULL,
        CONSTRAINT fk_run_event FOREIGN KEY (tenant_id, run_id) REFERENCES {schema}.t_ai_runs (tenant_id, id),
        CONSTRAINT uq_run_event_sequence UNIQUE (run_id, seq),
        CONSTRAINT ck_run_event_sequence CHECK (seq > 0)
    """,
    "t_ai_run_outbox": """
        event_id VARCHAR(32) NOT NULL, topic VARCHAR(16) NOT NULL, next_at TIMESTAMPTZ NOT NULL, published_at TIMESTAMPTZ,
        PRIMARY KEY (event_id, topic),
        CONSTRAINT fk_run_notification FOREIGN KEY (event_id) REFERENCES {schema}.t_ai_run_events (id),
        CONSTRAINT ck_run_outbox_topic CHECK (topic IN ('event','ready'))
    """,
}

_INDEXES = {
    "t_ai_runs": (
        "UNIQUE INDEX uq_run_active_scope ON {} (tenant_id, scope_id) WHERE terminal_at IS NULL",
        "INDEX ix_run_phase ON {} (status, updated_at, id)",
    ),
    "t_ai_run_requests": (
        "INDEX ix_run_reservation_quota ON {} (actor_ref, operation, issued_at)",
        "INDEX ix_run_reservation_expiry ON {} (first_until, id) WHERE closed_at IS NULL AND accepted_at IS NULL",
        "INDEX ix_run_request_retention ON {} (retain_until, id)",
        "INDEX ix_run_request_result ON {} (tenant_id, run_id)",
    ),
    "t_ai_run_interactions": (
        "UNIQUE INDEX uq_run_open_interaction ON {} (run_id) WHERE state = 'open'",
        "INDEX ix_run_interaction_expiry ON {} (expires_at, id) WHERE state = 'open'",
    ),
    "t_ai_run_events": (
        "UNIQUE INDEX uq_run_terminal_event ON {} (run_id) WHERE kind IN ('run.completed','run.failed','run.cancelled','run.interrupted')",
        "UNIQUE INDEX uq_run_cancel_event ON {} (run_id) WHERE kind = 'run.cancel_requested'",
    ),
    "t_ai_run_outbox": ("INDEX ix_run_outbox_pending ON {} (next_at, event_id) WHERE published_at IS NULL",),
}


def _create(db: sa.Connection, names: set[str], *, temporary: bool = False) -> None:
    schema = "pg_temp" if temporary else "usr_ai"
    prefix = "CREATE TEMP TABLE" if temporary else "CREATE TABLE"
    for table, ddl in _TABLES.items():
        if table in names:
            qualified = f"{schema}.{table}"
            db.exec_driver_sql(f"{prefix} {qualified} ({ddl.format(schema=schema)})")
            for index in _INDEXES.get(table, ()):
                db.exec_driver_sql("CREATE " + index.format(qualified))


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
         -- Startup creates missing tables from the newest models first. This one belongs to 5e8b27c4d9a1.
         WHERE i.indrelid = CAST(:table AS regclass) AND c.relname <> 'ix_run_agent' ORDER BY c.relname
    """),
}


def _lock_and_validate(db: sa.Connection) -> set[str]:
    present = set(sa.inspect(db).get_table_names(schema="usr_ai")).intersection(_TABLES)
    if not present:
        return present
    # Follow the runtime order, in particular before the downgrade's empty
    # check. An insert in flight must commit or roll back before we decide.
    order = ("t_ai_run_issuer", "t_ai_run_requests", "t_ai_canvas_run_scopes", "t_ai_runs", "t_ai_run_interactions", "t_ai_run_events", "t_ai_run_outbox")
    tables = ", ".join(f"usr_ai.{table}" for table in order if table in present)
    db.exec_driver_sql(f"LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE")
    with db.begin_nested() as probe:
        _create(db, set(_TABLES), temporary=True)
        for table in sorted(present):
            for kind, query in _SHAPE.items():
                reference = db.execute(query, {"table": f"pg_temp.{table}"}).all()
                if db.execute(query, {"table": f"usr_ai.{table}"}).all() != reference:
                    raise RuntimeError(f"Incompatible Run admission {kind} on {table}")
        probe.rollback()
    return present


def upgrade() -> None:
    db = op.get_bind()
    present = _lock_and_validate(db)
    _create(db, _TABLES.keys() - present)


def downgrade() -> None:
    db = op.get_bind()
    if _lock_and_validate(db) != set(_TABLES):
        raise RuntimeError("Incomplete Run admission ledger")
    if any(db.scalar(sa.text(f"SELECT EXISTS(SELECT 1 FROM usr_ai.{table})")) for table in _TABLES):
        raise RuntimeError("Cannot discard Run admission or issuer records")
    for table in reversed(_TABLES):
        op.drop_table(table, schema="usr_ai")
