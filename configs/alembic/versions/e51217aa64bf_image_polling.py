"""Resume accepted image operations after restart without storing keys or temporary URLs."""

import sqlalchemy as sa
from alembic import op

revision: str = "e51217aa64bf"
down_revision: str = "cc310d5ab54e"
branch_labels: str | None = None
depends_on: str | None = None
_SCHEMA = "usr_ai"
_TABLE = "t_ai_image_batches"
_INDEX = "ix_image_batch_poll"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {item["name"] for item in inspector.get_columns(_TABLE, schema=_SCHEMA)}
    if "upstream_id" not in columns:
        op.add_column(_TABLE, sa.Column("upstream_id", sa.String(192), nullable=True), schema=_SCHEMA)
    if "next_poll_at" not in columns:
        op.add_column(_TABLE, sa.Column("next_poll_at", sa.DateTime(timezone=True), nullable=True), schema=_SCHEMA)
    if _INDEX not in {item["name"] for item in inspector.get_indexes(_TABLE, schema=_SCHEMA)}:
        op.create_index(_INDEX, _TABLE, ["next_poll_at"], schema=_SCHEMA, postgresql_where=sa.text("next_poll_at IS NOT NULL"))


def downgrade() -> None:
    op.execute(sa.text(f'LOCK TABLE "{_SCHEMA}".{_TABLE} IN ACCESS EXCLUSIVE MODE'))
    batches = sa.table(_TABLE, sa.column("upstream_id"), sa.column("next_poll_at"), schema=_SCHEMA)
    pending = sa.or_(batches.c.upstream_id.is_not(None), batches.c.next_poll_at.is_not(None))
    if op.get_bind().scalar(sa.select(sa.exists().where(pending))):
        raise RuntimeError("Reconcile accepted image operations before downgrade.")
    op.drop_index(_INDEX, table_name=_TABLE, schema=_SCHEMA)
    op.drop_column(_TABLE, "next_poll_at", schema=_SCHEMA)
    op.drop_column(_TABLE, "upstream_id", schema=_SCHEMA)
