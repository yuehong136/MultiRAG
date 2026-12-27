"""Reserve an active dataset name once per tenant, independently of case."""

import sqlalchemy as sa
from alembic import op

revision = "7b4012ed637a"
down_revision = "6d62c380f9bf"
branch_labels = None
depends_on = None

_INDEX = "idx_kb_tenant_name_ci"
_TABLE = "t_ai_knowledgebases"


def upgrade() -> None:
    db = op.get_bind()
    if not sa.inspect(db).has_table(_TABLE, schema="usr_ai"):
        # Bootstrap creates missing tables from the current metadata.
        return
    found = db.execute(
        sa.text("""
        SELECT i.indisunique AND i.indisvalid AND i.indnkeyatts = 2
               AND pg_get_indexdef(c.oid, 1, false) = 'tenant_id'
               AND pg_get_indexdef(c.oid, 2, false) IN ('lower((name)::text)', 'lower(name)')
               AND pg_get_expr(i.indpred, i.indrelid) IN ('((status)::text = ''1''::text)', '(status = ''1''::text)')
          FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
         WHERE i.indrelid = 'usr_ai.t_ai_knowledgebases'::regclass AND c.relname = :index
    """),
        {"index": _INDEX},
    ).one_or_none()
    if found is not None:
        if not found[0]:
            raise RuntimeError(f"Incompatible index {_INDEX}")
        return
    duplicates = db.scalar(
        sa.text("""
        SELECT count(*) FROM (
            SELECT tenant_id, lower(name) FROM usr_ai.t_ai_knowledgebases
            WHERE status = '1' GROUP BY tenant_id, lower(name) HAVING count(*) > 1
        ) AS conflicts
    """)
    )
    if duplicates:
        raise RuntimeError(f"Resolve {duplicates} duplicate active dataset name groups within tenants before migration")
    op.create_index(_INDEX, _TABLE, ["tenant_id", sa.text("lower(name)")], unique=True, schema="usr_ai", postgresql_where=sa.text("status = '1'"))


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE, schema="usr_ai", if_exists=True)
