"""Add isolated, revisioned image working copies. No backfill or alteration of published versions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "ea3280bf6217"
down_revision = "da679b141f03"
branch_labels = None
depends_on = None
_SCHEMA = "usr_ai"
_TABLE = "t_ai_image_layout_draft"


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table(_TABLE, schema=_SCHEMA):
        op.create_table(
            _TABLE,
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("tenant_id", sa.String(32), nullable=False),
            sa.Column("owner_id", sa.String(32), nullable=False),
            sa.Column("artwork_id", sa.String(32), sa.ForeignKey(f"{_SCHEMA}.t_ai_image_artwork.id"), nullable=False),
            sa.Column("base_version_id", sa.String(32), sa.ForeignKey(f"{_SCHEMA}.t_ai_image_version.id"), nullable=False),
            sa.Column("revision", sa.Integer(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("content", postgresql.JSONB(), nullable=False),
            sa.Column("offer", postgresql.JSONB(), nullable=False),
            sa.Column("candidate", postgresql.JSONB(), nullable=False),
            sa.CheckConstraint("revision > 0", name="ck_image_layout_draft_revision"),
            schema=_SCHEMA,
        )
    if not any(i["name"] == "ix_image_layout_draft_base" for i in sa.inspect(op.get_bind()).get_indexes(_TABLE, schema=_SCHEMA)):
        op.create_index("ix_image_layout_draft_base", _TABLE, ["tenant_id", "owner_id", "artwork_id", "base_version_id", "updated_at", "id"], schema=_SCHEMA)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(f'SELECT EXISTS (SELECT 1 FROM "{_SCHEMA}"."{_TABLE}")')):
        raise RuntimeError("Image layout drafts exist. Disable writes and keep the draft table.")
    op.drop_table(_TABLE, schema=_SCHEMA)
