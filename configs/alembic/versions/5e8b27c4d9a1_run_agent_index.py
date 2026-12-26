"""Find the Runs of one person with one Agent, and all Runs of an Agent."""

import sqlalchemy as sa
from alembic import op

revision = "5e8b27c4d9a1"
down_revision = "2d8f61b7a3c5"
branch_labels = None
depends_on = None

_INDEX = "CREATE INDEX ix_run_agent ON usr_ai.t_ai_runs USING btree (((target ->> 'id'::text)), actor_ref, created_at, id)"
# The server prints the same text for every spelling of an equal index.
_FOUND = sa.text("""
    SELECT pg_catalog.pg_get_indexdef(i.indexrelid), i.indisvalid
      FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class c ON i.indexrelid = c.oid
     WHERE i.indrelid = 'usr_ai.t_ai_runs'::regclass AND c.relname = 'ix_run_agent'
""")


def upgrade() -> None:
    db = op.get_bind()
    found = db.execute(_FOUND).one_or_none()
    if found is None:
        db.exec_driver_sql(_INDEX)
    elif tuple(found) != (_INDEX, True):
        raise RuntimeError("Incompatible index ix_run_agent")


def downgrade() -> None:
    op.get_bind().exec_driver_sql("DROP INDEX IF EXISTS usr_ai.ix_run_agent")
