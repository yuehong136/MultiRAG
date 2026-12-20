"""Private annotation drafts and individually claimable edit attempts. No backfill."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "f38edc4b716a"
down_revision = "ea3280bf6217"
branch_labels = None
depends_on = None
_SCHEMA = "usr_ai"
_DRAFT = "t_ai_image_edit_draft"
_ITEM = "t_ai_image_edit_item"


def _common() -> list[sa.Column]:
    return [
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("tenant_id", sa.String(32), nullable=False),
        sa.Column("owner_id", sa.String(32), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    ]


def upgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_DRAFT, schema=_SCHEMA):
        op.create_table(
            _DRAFT,
            *_common(),
            sa.Column("artwork_id", sa.String(32), sa.ForeignKey(f"{_SCHEMA}.t_ai_image_artwork.id"), nullable=False),
            sa.Column("base_version_id", sa.String(32), sa.ForeignKey(f"{_SCHEMA}.t_ai_image_version.id"), nullable=False),
            sa.Column("content", postgresql.JSONB(), nullable=False),
            sa.Column("offer", postgresql.JSONB(), nullable=False),
            sa.CheckConstraint("revision > 0", name="ck_image_edit_revision"),
            schema=_SCHEMA,
        )
    if not sa.inspect(conn).has_table(_ITEM, schema=_SCHEMA):
        op.create_table(
            _ITEM,
            *_common(),
            sa.Column("draft_id", sa.String(32), sa.ForeignKey(f"{_SCHEMA}.{_DRAFT}.id", ondelete="CASCADE"), nullable=False),
            sa.Column("run_id", sa.String(32), sa.ForeignKey(f"{_SCHEMA}.t_ai_image_artwork_command.id"), nullable=False),
            sa.Column("task_id", sa.String(32), nullable=False),
            sa.Column("version_id", sa.String(32), sa.ForeignKey(f"{_SCHEMA}.t_ai_image_version.id"), nullable=False),
            sa.Column("batch_id", sa.String(32)),
            sa.Column("accepted_version_id", sa.String(32), sa.ForeignKey(f"{_SCHEMA}.t_ai_image_version.id")),
            sa.Column("position", sa.Integer(), nullable=False),
            sa.Column("state", sa.String(16), nullable=False),
            sa.Column("error_code", sa.String(64)),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("snapshot", postgresql.JSONB(), nullable=False),
            sa.UniqueConstraint("run_id", "task_id", name="uq_image_edit_run_task"),
            sa.UniqueConstraint("batch_id", name="uq_image_edit_batch"),
            sa.CheckConstraint("state IN ('waiting','running','ready','accepted','discarded','failed','unknown','cancelled','removed')", name="ck_image_edit_state"),
            sa.CheckConstraint("revision > 0 AND position BETWEEN 0 AND 5", name="ck_image_edit_position"),
            schema=_SCHEMA,
        )
    for table, name, columns, where in [
        (_DRAFT, "ix_image_edit_draft_base", ["tenant_id", "owner_id", "artwork_id", "base_version_id", "updated_at", "id"], None),
        (_ITEM, "ix_image_edit_history", ["draft_id", "task_id", "created_at", "id"], None),
        (_ITEM, "ix_image_edit_due", ["state", "created_at", "position"], "state IN ('waiting','running')"),
        (_ITEM, "uq_image_edit_active_owner", ["tenant_id", "owner_id"], "state = 'running'"),
    ]:
        if not any(index["name"] == name for index in sa.inspect(conn).get_indexes(table, schema=_SCHEMA)):
            op.create_index(name, table, columns, unique=name.startswith("uq_"), schema=_SCHEMA, postgresql_where=sa.text(where) if where else None)


def downgrade() -> None:
    conn = op.get_bind()
    for table in (_ITEM, _DRAFT):
        if conn.scalar(sa.text(f'SELECT EXISTS (SELECT 1 FROM "{_SCHEMA}"."{table}")')):
            raise RuntimeError("Image edit drafts or attempts exist. Disable edits and keep both tables.")
    for table in (_ITEM, _DRAFT):
        op.drop_table(table, schema=_SCHEMA)
