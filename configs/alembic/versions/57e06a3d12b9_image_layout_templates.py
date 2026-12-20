"""Private, immutable image templates. Leave published versions and existing drafts intact."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "57e06a3d12b9"
down_revision = "9fc732adf816"
branch_labels = None
depends_on = None
_SCHEMA = "usr_ai"
_TABLE = "t_ai_image_layout_template"
_INDEX = "ix_image_template_work"


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table(_TABLE, schema=_SCHEMA):
        op.create_table(
            _TABLE,
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("tenant_id", sa.String(32), nullable=False),
            sa.Column("owner_id", sa.String(32), nullable=False),
            sa.Column("artwork_id", sa.String(32), sa.ForeignKey(f"{_SCHEMA}.t_ai_image_artwork.id"), nullable=False),
            sa.Column("base_version_id", sa.String(32), sa.ForeignKey(f"{_SCHEMA}.t_ai_image_version.id"), nullable=False),
            sa.Column("source_draft_id", sa.String(32), nullable=False),
            sa.Column("source_revision", sa.Integer(), nullable=False),
            sa.Column("background_batch_id", sa.String(32), nullable=True),
            sa.Column("name", sa.String(80), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("content", postgresql.JSONB(), nullable=False),
            sa.CheckConstraint("source_revision > 0", name="ck_image_template_revision"),
            schema=_SCHEMA,
        )
    if not any(i["name"] == _INDEX for i in sa.inspect(op.get_bind()).get_indexes(_TABLE, schema=_SCHEMA)):
        op.create_index(_INDEX, _TABLE, ["tenant_id", "owner_id", "artwork_id", "base_version_id", "created_at", "id"], schema=_SCHEMA)


def downgrade() -> None:
    db = op.get_bind()
    if db.scalar(sa.text(f'SELECT EXISTS (SELECT 1 FROM "{_SCHEMA}"."{_TABLE}")')):
        raise RuntimeError("Image templates exist. Keep the template table.")
    drafts = "t_ai_image_layout_draft"
    if sa.inspect(db).has_table(drafts, schema=_SCHEMA) and db.scalar(sa.text(f"""SELECT EXISTS (SELECT 1 FROM "{_SCHEMA}"."{drafts}" WHERE content ->> 'template' IS NOT NULL)""")):
        raise RuntimeError("Image template drafts exist. Keep the template table.")
    op.drop_table(_TABLE, schema=_SCHEMA)
