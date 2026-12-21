"""Append-only Studio skills. No rewrite of projects, media, or earlier trial receipts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "93f27af5d1bc"
down_revision = "74b2198fe4a6"
branch_labels = None
depends_on = None
_TABLE = "t_ai_studio_skill"
_SCHEMA = "usr_ai"


def upgrade() -> None:
    db = op.get_bind()
    if not sa.inspect(db).has_table(_TABLE, schema=_SCHEMA):
        op.create_table(
            _TABLE,
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("tenant_id", sa.String(32), nullable=False),
            sa.Column("owner_id", sa.String(32), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("request_id", sa.String(96), nullable=False),
            sa.Column("fingerprint", sa.String(64), nullable=False),
            sa.Column("series_id", sa.String(32), nullable=False),
            sa.Column("number", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(80), nullable=False),
            sa.Column("visibility", sa.String(12), nullable=False),
            sa.Column("recipe", JSONB(), nullable=False),
            sa.Column("binding", JSONB()),
            sa.UniqueConstraint("tenant_id", "owner_id", "request_id", name="uq_studio_skill_request"),
            sa.UniqueConstraint("series_id", "number", name="uq_studio_skill_edition"),
            sa.CheckConstraint("number > 0", name="ck_studio_skill_number"),
            sa.CheckConstraint("visibility IN ('private','team','retired')", name="ck_studio_skill_visibility"),
            schema=_SCHEMA,
        )
    indexes = {i["name"] for i in sa.inspect(db).get_indexes(_TABLE, schema=_SCHEMA)}
    if "ix_studio_skill_recent" not in indexes:
        op.create_index("ix_studio_skill_recent", _TABLE, ["tenant_id", "created_at", "id"], schema=_SCHEMA)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM usr_ai.t_ai_studio_skill)")):
        raise RuntimeError("Studio skill editions exist. Retain the table.")
    op.drop_table(_TABLE, schema=_SCHEMA)
