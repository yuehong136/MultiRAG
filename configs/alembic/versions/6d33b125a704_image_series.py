"""Private image series, recoverable local runs and project pins."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "6d33b125a704"
down_revision = "57e06a3d12b9"
branch_labels = None
depends_on = None
_SCHEMA = "usr_ai"
_SERIES = "t_ai_image_series"
_RUN = "t_ai_image_series_run"
_ASSET = "t_ai_image_project_asset"


def _owner() -> list[sa.Column]:
    return [sa.Column("id", sa.String(32), primary_key=True), sa.Column("tenant_id", sa.String(32), nullable=False), sa.Column("owner_id", sa.String(32), nullable=False)]


def upgrade() -> None:
    db = op.get_bind()
    inspector = sa.inspect(db)
    if not inspector.has_table(_SERIES, schema=_SCHEMA):
        op.create_table(
            _SERIES,
            *_owner(),
            sa.Column("artwork_id", sa.String(32), sa.ForeignKey("usr_ai.t_ai_image_artwork.id"), nullable=False),
            sa.Column("template_id", sa.String(32), sa.ForeignKey("usr_ai.t_ai_image_layout_template.id"), nullable=False),
            sa.Column("revision", sa.Integer(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("content", postgresql.JSONB(), nullable=False),
            sa.CheckConstraint("revision > 0", name="ck_image_series_revision"),
            schema=_SCHEMA,
        )
    if not inspector.has_table(_RUN, schema=_SCHEMA):
        op.create_table(
            _RUN,
            *_owner(),
            sa.Column("series_id", sa.String(32), sa.ForeignKey(f"{_SCHEMA}.{_SERIES}.id"), nullable=False),
            sa.Column("revision", sa.Integer(), nullable=False),
            sa.Column("plan_digest", sa.String(64), nullable=False),
            sa.Column("state", sa.String(16), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("lease", sa.String(32), nullable=True),
            sa.Column("items", postgresql.JSONB(), nullable=False),
            sa.UniqueConstraint("series_id", "plan_digest", name="uq_image_series_plan"),
            sa.CheckConstraint("revision > 0 AND state IN ('queued','running','complete','partial','failed')", name="ck_image_series_run_state"),
            schema=_SCHEMA,
        )
    if not inspector.has_table(_ASSET, schema=_SCHEMA):
        op.create_table(
            _ASSET,
            *_owner(),
            sa.Column("artwork_id", sa.String(32), sa.ForeignKey("usr_ai.t_ai_image_artwork.id"), nullable=False),
            sa.Column("version_id", sa.String(32), sa.ForeignKey("usr_ai.t_ai_image_version.id"), nullable=False),
            sa.Column("layer_id", sa.String(32), nullable=True),
            sa.Column("role", sa.String(16), nullable=False),
            sa.Column("digest", sa.String(64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint("role IN ('original','product','background','style','composition')", name="ck_image_project_role"),
            schema=_SCHEMA,
        )
    for table, name, columns in (
        (_SERIES, "ix_image_series_work", ["tenant_id", "owner_id", "artwork_id", "template_id", "updated_at"]),
        (_RUN, "ix_image_series_due", ["state", "due_at"]),
        (_ASSET, "ix_image_project_work", ["tenant_id", "owner_id", "artwork_id", "created_at"]),
        (_ASSET, "ix_image_project_source", ["version_id"]),
    ):
        if not any(i["name"] == name for i in sa.inspect(db).get_indexes(table, schema=_SCHEMA)):
            op.create_index(name, table, columns, schema=_SCHEMA, postgresql_where=sa.text("state IN ('queued','running')") if table == _RUN else None)


def downgrade() -> None:
    db = op.get_bind()
    for table in (_RUN, _ASSET, _SERIES):
        if db.scalar(sa.text(f'SELECT EXISTS (SELECT 1 FROM "{_SCHEMA}"."{table}")')):
            raise RuntimeError("Image series or project assets exist. Keep the series tables.")
    for table in (_RUN, _ASSET, _SERIES):
        op.drop_table(table, schema=_SCHEMA)
