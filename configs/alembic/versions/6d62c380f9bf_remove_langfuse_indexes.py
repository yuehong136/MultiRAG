"""Drop only the three ordinary credential and endpoint indexes created by the ORM."""

import sqlalchemy as sa
from alembic import op

revision = "6d62c380f9bf"
down_revision = "5e8b27c4d9a1"
branch_labels = None
depends_on = None

_TABLE = "t_ai_tenant_langfuse"
_COLUMNS = ("secret_key", "public_key", "host")


def _indexes(*, restore: bool) -> None:
    db = op.get_bind()
    if not sa.inspect(db).has_table(_TABLE, schema="usr_ai"):
        return
    for column in _COLUMNS:
        name = f"ix_usr_ai_{_TABLE}_{column}"
        definition = db.scalar(sa.text("SELECT indexdef FROM pg_indexes WHERE schemaname = 'usr_ai' AND indexname = :name"), {"name": name})
        if definition is None:
            if restore:
                op.create_index(name, _TABLE, [column], schema="usr_ai")
        elif definition != f"CREATE INDEX {name} ON usr_ai.{_TABLE} USING btree ({column})":
            raise RuntimeError(f"Incompatible Langfuse index {name}")
        elif not restore:
            op.drop_index(name, table_name=_TABLE, schema="usr_ai")


def upgrade() -> None:
    _indexes(restore=False)


def downgrade() -> None:
    _indexes(restore=True)
