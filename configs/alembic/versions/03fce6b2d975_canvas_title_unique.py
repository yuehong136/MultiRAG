"""Reserve one title per canvas owner and category without changing existing drafts."""

import sqlalchemy as sa
from alembic import op

revision = "03fce6b2d975"
down_revision = "7b4012ed637a"
branch_labels = None
depends_on = None

_INDEX = "idx_user_canvas_user_category_title"
_TABLE = "t_ai_user_canvases"


def upgrade() -> None:
    db = op.get_bind()
    if not sa.inspect(db).has_table(_TABLE, schema="usr_ai"):
        # Bootstrap creates missing tables from the current metadata.
        return
    found = db.execute(
        sa.text("""
        SELECT i.indisunique AND i.indisvalid AND i.indnkeyatts = 3
               AND i.indpred IS NULL AND i.indexprs IS NULL
               AND NOT COALESCE((to_jsonb(i)->>'indnullsnotdistinct')::boolean, false)
               AND pg_get_indexdef(c.oid, 1, false) = 'user_id'
               AND pg_get_indexdef(c.oid, 2, false) = 'canvas_category'
               AND pg_get_indexdef(c.oid, 3, false) = 'title'
          FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
         WHERE i.indrelid = 'usr_ai.t_ai_user_canvases'::regclass AND c.relname = :index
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
            SELECT user_id, canvas_category, title FROM usr_ai.t_ai_user_canvases
            WHERE title IS NOT NULL
            GROUP BY user_id, canvas_category, title HAVING count(*) > 1
        ) AS conflicts
        """)
    )
    if duplicates:
        raise RuntimeError(f"Resolve {duplicates} duplicate canvas title groups within owners and categories before migration")
    op.create_index(_INDEX, _TABLE, ["user_id", "canvas_category", "title"], unique=True, schema="usr_ai")


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE, schema="usr_ai", if_exists=True)
