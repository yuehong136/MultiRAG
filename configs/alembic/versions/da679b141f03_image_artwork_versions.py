"""Create private artwork histories and their file retention graph. No backfill."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "da679b141f03"
down_revision = "fa7298cbe416"
branch_labels = None
depends_on = None
_SCHEMA = "usr_ai"


def upgrade() -> None:
    # On a fresh install bootstrap may already have created tables from metadata.
    existing = set(sa.inspect(op.get_bind()).get_table_names(schema=_SCHEMA))
    if "t_ai_image_artwork" not in existing:
        op.create_table(
            "t_ai_image_artwork",
            sa.Column("title", sa.String(length=160), nullable=False),
            sa.Column("primary_version_id", sa.String(length=32), nullable=True),
            sa.Column("revision", sa.Integer(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("state", sa.String(length=16), nullable=False),
            sa.Column("id", sa.String(length=32), nullable=False),
            sa.Column("tenant_id", sa.String(length=32), nullable=False),
            sa.Column("owner_id", sa.String(length=32), nullable=False),
            sa.CheckConstraint("revision > 0 AND state IN ('pending','active','removed')", name="ck_image_artwork_state"),
            sa.PrimaryKeyConstraint("id"),
            schema=_SCHEMA,
        )
        op.create_index("ix_image_artwork_owner", "t_ai_image_artwork", ["tenant_id", "owner_id", "updated_at", "id"], unique=False, schema=_SCHEMA)
    if "t_ai_image_artwork_command" not in existing:
        op.create_table(
            "t_ai_image_artwork_command",
            sa.Column("request_id", sa.String(length=96), nullable=False),
            sa.Column("operation", sa.String(length=16), nullable=False),
            sa.Column("fingerprint", sa.String(length=64), nullable=False),
            sa.Column("artwork_id", sa.String(length=32), nullable=False),
            sa.Column("parent_version_id", sa.String(length=32), nullable=True),
            sa.Column("batch_id", sa.String(length=32), nullable=True),
            sa.Column("state", sa.String(length=16), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("result", postgresql.JSONB(), nullable=False),
            sa.Column("id", sa.String(length=32), nullable=False),
            sa.Column("tenant_id", sa.String(length=32), nullable=False),
            sa.Column("owner_id", sa.String(length=32), nullable=False),
            sa.ForeignKeyConstraint(
                ["artwork_id"],
                [f"{_SCHEMA}.t_ai_image_artwork.id"],
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("tenant_id", "owner_id", "request_id", name="uq_image_artwork_request"),
            schema=_SCHEMA,
        )
        op.create_index("ix_image_artwork_command_batch", "t_ai_image_artwork_command", ["batch_id"], unique=False, schema=_SCHEMA)
        op.create_index("ix_image_artwork_command_due", "t_ai_image_artwork_command", ["state", "updated_at"], unique=False, schema=_SCHEMA, postgresql_where=sa.text("state IN ('pending','cleanup')"))
        op.create_index("ix_image_artwork_command_work", "t_ai_image_artwork_command", ["artwork_id", "state"], unique=False, schema=_SCHEMA)
    if "t_ai_image_version" not in existing:
        op.create_table(
            "t_ai_image_version",
            sa.Column("artwork_id", sa.String(length=32), nullable=False),
            sa.Column("parent_version_id", sa.String(length=32), nullable=True),
            sa.Column("operation", sa.String(length=16), nullable=False),
            sa.Column("batch_id", sa.String(length=32), nullable=True),
            sa.Column("output_index", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("output", postgresql.JSONB(), nullable=False),
            sa.Column("state", sa.String(length=16), nullable=False),
            sa.Column("id", sa.String(length=32), nullable=False),
            sa.Column("tenant_id", sa.String(length=32), nullable=False),
            sa.Column("owner_id", sa.String(length=32), nullable=False),
            sa.CheckConstraint(
                "(operation = 'compose' AND parent_version_id IS NOT NULL AND batch_id IS NULL AND output_index IS NULL) OR (operation IN ('import','generate','edit','mask','split') AND batch_id IS NOT NULL AND output_index IS NOT NULL AND output_index >= 0)",
                name="ck_image_version_source",
            ),
            sa.CheckConstraint("state IN ('active','removed')", name="ck_image_version_state"),
            sa.ForeignKeyConstraint(
                ["artwork_id"],
                [f"{_SCHEMA}.t_ai_image_artwork.id"],
            ),
            sa.ForeignKeyConstraint(
                ["parent_version_id"],
                [f"{_SCHEMA}.t_ai_image_version.id"],
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("tenant_id", "owner_id", "batch_id", "output_index", name="uq_image_version_candidate"),
            schema=_SCHEMA,
        )
        op.create_index("ix_image_version_parent", "t_ai_image_version", ["parent_version_id", "created_at", "id"], unique=False, schema=_SCHEMA)
        op.create_index("ix_image_version_work", "t_ai_image_version", ["artwork_id", "created_at", "id"], unique=False, schema=_SCHEMA)
    if "t_ai_image_favorite" not in existing:
        op.create_table(
            "t_ai_image_favorite",
            sa.Column("version_id", sa.String(length=32), nullable=False),
            sa.Column("id", sa.String(length=32), nullable=False),
            sa.Column("tenant_id", sa.String(length=32), nullable=False),
            sa.Column("owner_id", sa.String(length=32), nullable=False),
            sa.ForeignKeyConstraint(
                ["version_id"],
                [f"{_SCHEMA}.t_ai_image_version.id"],
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("tenant_id", "owner_id", "version_id", name="uq_image_favorite"),
            schema=_SCHEMA,
        )
    if "t_ai_image_render" not in existing:
        op.create_table(
            "t_ai_image_render",
            sa.Column("version_id", sa.String(length=32), nullable=False),
            sa.Column("purpose", sa.String(length=16), nullable=False),
            sa.Column("renderer_version", sa.String(length=64), nullable=False),
            sa.Column("spec_digest", sa.String(length=64), nullable=False),
            sa.Column("state", sa.String(length=16), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("file_id", sa.String(length=32), nullable=True),
            sa.Column("width", sa.Integer(), nullable=True),
            sa.Column("height", sa.Integer(), nullable=True),
            sa.Column("error_code", sa.String(length=48), nullable=True),
            sa.Column("id", sa.String(length=32), nullable=False),
            sa.Column("tenant_id", sa.String(length=32), nullable=False),
            sa.Column("owner_id", sa.String(length=32), nullable=False),
            sa.CheckConstraint("state IN ('queued','running','ready','failed')", name="ck_image_render_state"),
            sa.ForeignKeyConstraint(
                ["version_id"],
                [f"{_SCHEMA}.t_ai_image_version.id"],
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("version_id", "purpose", "renderer_version", "spec_digest", name="uq_image_render_spec"),
            schema=_SCHEMA,
        )
        op.create_index("ix_image_render_queue", "t_ai_image_render", ["state", "updated_at"], unique=False, schema=_SCHEMA, postgresql_where=sa.text("state IN ('queued','running')"))
    if "t_ai_image_version_ref" not in existing:
        op.create_table(
            "t_ai_image_version_ref",
            sa.Column("version_id", sa.String(length=32), nullable=True),
            sa.Column("command_id", sa.String(length=32), nullable=True),
            sa.Column("role", sa.String(length=16), nullable=False),
            sa.Column("ordinal", sa.Integer(), nullable=False),
            sa.Column("file_id", sa.String(length=32), nullable=False),
            sa.Column("source_version_id", sa.String(length=32), nullable=True),
            sa.Column("id", sa.String(length=32), nullable=False),
            sa.Column("tenant_id", sa.String(length=32), nullable=False),
            sa.Column("owner_id", sa.String(length=32), nullable=False),
            sa.CheckConstraint("(version_id IS NULL) <> (command_id IS NULL)", name="ck_image_ref_target"),
            sa.ForeignKeyConstraint(
                ["command_id"],
                [f"{_SCHEMA}.t_ai_image_artwork_command.id"],
            ),
            sa.ForeignKeyConstraint(
                ["version_id"],
                [f"{_SCHEMA}.t_ai_image_version.id"],
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("command_id", "role", "ordinal", name="uq_image_command_ref"),
            sa.UniqueConstraint("version_id", "role", "ordinal", name="uq_image_version_ref"),
            schema=_SCHEMA,
        )
        op.create_index("ix_image_ref_file", "t_ai_image_version_ref", ["owner_id", "file_id"], unique=False, schema=_SCHEMA)
        op.create_index("ix_image_ref_source", "t_ai_image_version_ref", ["source_version_id"], unique=False, schema=_SCHEMA)


def downgrade() -> None:
    tables = ("t_ai_image_version_ref", "t_ai_image_render", "t_ai_image_favorite", "t_ai_image_version", "t_ai_image_artwork_command", "t_ai_image_artwork")
    for table in tables:
        if op.get_bind().scalar(sa.text(f'SELECT EXISTS (SELECT 1 FROM "{_SCHEMA}"."{table}")')):
            raise RuntimeError("Artwork records exist. Disable writes and keep the retention tables.")
    for table in tables:
        op.drop_table(table, schema=_SCHEMA)
